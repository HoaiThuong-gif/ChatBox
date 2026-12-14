"""Ground exact, typed facts about an explicitly identified object."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
import re
import unicodedata

from app.models.chat import DocumentChatResponse, DocumentSource, EvidenceAssessment, EvidenceFinding, VerifiedFactGroup
from app.services.developer_debug import enabled, evidence, evidence_source
from app.services.evidence_units import QUANTITY_IN_SENTENCE, normalized_quantity


IDENTIFIER = re.compile(r"(?<!\w)[a-z]+(?:[-_][a-z]+)*[-_]?\d+[a-z0-9]*(?:[-_][a-z0-9]+)*(?!\w)", re.I | re.ASCII)
ATTRIBUTES = {
    "ram": (r"ram|bo nho (?:tam|truy cap ngau nhien)|bo nho|memory", {"bytes"}),
    "cpu": (r"cpu|bo xu ly|processor|nhan xu ly|loi xu ly", {"cores", "hertz"}),
    "storage": (r"o cung|luu tru|storage|ssd|hdd|dia cung", {"bytes"}),
    "warranty": (r"bao hanh|warranty", {"months", "days"}),
    "graphics": (r"card do hoa|gpu|graphics card", set()),
}
ATTRIBUTE_PATTERNS = {key: re.compile(rf"\b(?:{pattern})\b") for key, (pattern, _) in ATTRIBUTES.items()}
OVERVIEW = re.compile(r"\b(?:thong so(?: ky thuat)?|tom tat|cau hinh|specifications|specs|summary)\b")
CONTEXTUAL = re.compile(r"\b(?:neu|khi|tru khi|ngoai tru|chi khi|dieu kien|hoac|if|unless|or|"
                        r"toi thieu|toi da|it nhat|nhieu nhat|qua|sau|truoc|tu|hien tai|mac dinh|"
                        r"khong|not|minimum|maximum|up to|at least)\b")
CONDITION_SCOPE = re.compile(r"\b(?:moi truong|pham vi|ap dung|che do|dieu kien|environment|mode|configuration)\b.*")
CLAUSE_CONDITION = re.compile(r"\b(?:cho|theo|doi voi|chi danh cho|for|under)\b")
PERIOD = re.compile(r"\b(?:(?:nam|year)\s+((?:19|20)\d{2})|v\d+|(?:rev|ban|version|phien ban)\s+\d+)\b")
FILENAME_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
CLAUSE_BREAK = re.compile(r"(?<=[.!?;])\s+(?!\d)|\n+")
VALUE_GUARD = re.compile(r"^\s*(?:[.!?;)]|$)")
CPU_CORE_REQUEST = re.compile(r"\b(?:nhan|loi|cores?)\b")
CPU_CLOCK_REQUEST = re.compile(r"\b(?:xung nhip|toc do|clock|ghz|mhz)\b")
FEE_ATTRIBUTE = re.compile(r"\bphi (?:chuyen khoan )?(noi bo|quoc te|rut tien mat|duy tri|gia han)\b")
FACT_ATTRIBUTES = {
    "passport": r"\b(?:ma|so) ho chieu\b|\bpassport (?:id|number)\b",
    "phone": r"\b(?:so dien thoai|so lien lac|phone number|telephone)\b",
    "tuition": r"\b(?:hoc phi|tien hoc|tuition)\b",
    "penalty": r"\b(?:tien phat|muc phat|phi phat|late fee|fine amount)\b",
    "expiry": r"\b(?:ngay het han|het han vao|expiration date|expiry date)\b",
}


def requested_fact_attributes(text: str) -> set[str]:
    normalized = fold(text)
    return ({key for key, pattern in FACT_ATTRIBUTES.items() if re.search(pattern, normalized)}
            | {f"fee:{match[1]}" for match in FEE_ATTRIBUTE.finditer(normalized)})


def fold(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text.casefold().replace("đ", "d"))
    return "".join(char for char in normalized if not unicodedata.combining(char))


def identifier_keys(text: str) -> set[str]:
    return {re.sub(r"[-_]", "", match[0].casefold()) for match in IDENTIFIER.finditer(text)}


def without_identifiers(text: str) -> str:
    return IDENTIFIER.sub(" ", text)


def attributes_for(text: str) -> set[str]:
    text = fold(without_identifiers(text))
    matches = {key for key, pattern in ATTRIBUTE_PATTERNS.items() if pattern.search(text)}
    # A generic memory term can be qualified explicitly as persistent storage.
    if matches >= {"ram", "storage"} and not re.search(r"\b(?:ram|bo nho tam)\b", text):
        matches.remove("ram")
    return matches


def clauses(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFC", " ".join(text.split()))
    return [clause.strip() for clause in CLAUSE_BREAK.split(normalized) if clause.strip()]


def source_key(source: DocumentSource) -> tuple:
    return (source.processing_key or source.document_id or source.memory_id or source.filename,)


def independent_sources(left: DocumentSource, right: DocumentSource) -> bool:
    for field in ("document_id", "processing_key", "memory_id"):
        value = getattr(left, field)
        if value is not None and value == getattr(right, field):
            return False
    return source_key(left) != source_key(right)


def representative_key(source: DocumentSource) -> tuple:
    return (source.filename.casefold(), source.filename, source.page or 0, source.chunk_id or 0)


def period_markers(text: str) -> set[str]:
    return {match[1] or match[0] for match in PERIOD.finditer(fold(text))}


@dataclass(frozen=True)
class Fact:
    source: DocumentSource
    clause: str
    entity: str
    attribute: str
    unit: str
    value: Decimal
    literal: str
    period: tuple[str, ...]
    condition: str


def scoped_facts(source: DocumentSource, entity: str, requested: set[str],
                 question_period: set[str], requested_unit: str | None, *, diagnostics: bool) -> list[Fact]:
    found = []
    for clause in clauses(source.excerpt):
        entities = identifier_keys(clause)
        attributes = attributes_for(clause)
        condition_text = fold(without_identifiers(clause))
        if entities != {entity}:
            reason = "entity_mismatch"
        elif len(attributes) != 1 or requested and not attributes & requested:
            reason = "attribute_mismatch"
        else:
            attribute = next(iter(attributes))
            quantities = list(QUANTITY_IN_SENTENCE.finditer(clause))
            filename = QUANTITY_IN_SENTENCE.sub(" ", source.filename.replace("-", " ").replace("_", " "))
            periods = tuple(sorted(period_markers(f"{source.context} {clause}") | set(FILENAME_YEAR.findall(filename))))
            eligible = [match for match in quantities if normalized_quantity(match)[0] in ATTRIBUTES[attribute][1]]
            if requested_unit:
                eligible = [match for match in eligible if normalized_quantity(match)[0] == requested_unit]
            heading = source.context.removeprefix(source.filename).strip()
            scope = CONDITION_SCOPE.search(fold(heading))
            condition = scope[0] if scope else ""
            if question_period and set(periods) != question_period:
                reason = "period_mismatch"
            elif len(eligible) != 1 or CONTEXTUAL.search(condition_text) or CLAUSE_CONDITION.search(condition_text):
                reason = "unverified_value_or_condition"
            elif not VALUE_GUARD.match(clause[eligible[0].end():]) and not (
                periods and attribute != "warranty" and
                re.fullmatch(r"\s*(?:vào |trong )?năm (?:19|20)\d{2}[.!?]?", clause[eligible[0].end():], re.I)
            ):
                reason = "unverified_value_suffix"
            else:
                unit, value = normalized_quantity(eligible[0])
                found.append(Fact(source, clause, entity, attribute, unit, value, eligible[0][0], periods, condition))
                reason = "entity_attribute_match"
        if diagnostics:
            evidence("fact_decision", candidates=[{"chunk_id": source.chunk_id, "filename": source.filename,
                                                    "quote": clause, "reason": reason}])
    return found


def verified_object_answer(question: str, shortlist: list[DocumentSource],
                           extra: list[DocumentSource]) -> DocumentChatResponse | None:
    entities = identifier_keys(question)
    requested = attributes_for(question)
    summary = bool(OVERVIEW.search(fold(question)))
    question_text = fold(without_identifiers(question))
    if len(entities) != 1 or (not summary and len(requested) != 1) or CONTEXTUAL.search(question_text):
        return None
    entity = next(iter(entities))
    diagnostics = enabled()
    period = period_markers(question)
    requested_unit = None
    if not summary and requested == {"cpu"}:
        if CPU_CORE_REQUEST.search(question_text):
            requested_unit = "cores"
        elif CPU_CLOCK_REQUEST.search(question_text):
            requested_unit = "hertz"
    if diagnostics:
        evidence("verification", start="verification", question=question, attempt="backend_facts",
                 with_context=False, partial=False, config={"typed_fact_verification": True}, candidates=[
                     dict(evidence_source(source), source_index=index) for index, source in enumerate(shortlist, 1)
                 ])
    primary = [fact for source in shortlist for fact in scoped_facts(source, entity, requested, period, requested_unit,
                                                                     diagnostics=diagnostics)]
    # Expand only attributes already grounded in the shortlist and only within the retrieved scope.
    scopes = {(fact.attribute, fact.unit, fact.period, fact.condition) for fact in primary}
    facts = primary + [fact for source in extra if scopes
                       for fact in scoped_facts(source, entity, requested, period, requested_unit, diagnostics=False)
                       if (fact.attribute, fact.unit, fact.period, fact.condition) in scopes]
    if not facts:
        if diagnostics:
            evidence("verified", status="failed", method="typed_fact_verification", candidates=[])
        return None

    groups = defaultdict(list)
    for fact in facts:
        groups[fact.attribute, fact.unit, fact.period, fact.condition].append(fact)
    lines, citations, findings, verified_groups = [], [], [], []
    for (attribute, unit, period_key, condition), group in groups.items():
        first_line, first_source = len(lines), len(citations)
        by_value = defaultdict(list)
        for fact in group:
            by_value[fact.value].append(fact)
        witness = next(((left, right) for index, left in enumerate(group) for right in group[index + 1:]
                        if left.value != right.value and independent_sources(left.source, right.source)), None)
        conflict = witness is not None
        for value in sorted(by_value):
            same = sorted(by_value[value], key=lambda fact: representative_key(fact.source))
            representative = same[0]
            scoped = bool(condition or period_key)
            lines.append(f"{representative.source.filename}: {representative.clause}"
                         if conflict or scoped else representative.clause)
            seen_sources = set()
            for fact in same:
                identity = source_key(fact.source)
                if identity not in seen_sources:
                    citations.append(fact.source.model_copy(update={"quote": fact.clause}))
                    seen_sources.add(identity)
            if diagnostics and len(same) > 1:
                evidence("duplicate_fact", entity=entity, attribute=attribute, value=str(value), unit=unit,
                         reason="stable_filename_page_chunk_order",
                         candidates=[dict(evidence_source(fact.source), quote=fact.clause,
                                          reason="representative_evidence" if fact is representative else "duplicate_fact")
                                     for fact in same])
        if conflict:
            lines.append("Các tài liệu có thông tin mâu thuẫn. Chưa đủ căn cứ xác định số liệu chính xác.")
            if diagnostics:
                evidence("conflict_verification", confirmed=True, entity=entity, attribute=attribute, unit=unit,
                         period=period_key, condition=condition, reason="different_values_same_scope_independent_sources",
                         pair=[{"chunk_id": fact.source.chunk_id, "filename": fact.source.filename,
                                "value": str(fact.value), "literal": fact.literal} for fact in witness],
                         candidates=[dict(evidence_source(fact.source), quote=fact.clause,
                                          value=str(fact.value), literal=fact.literal) for fact in group])
        elif diagnostics:
            evidence("conflict_verification", confirmed=False, entity=entity, attribute=attribute, unit=unit,
                     period=period_key, condition=condition, reason="no_independent_value_difference")
        ambiguous = len(by_value) > 1 and not conflict
        if ambiguous:
            lines.append("Nguồn nêu nhiều giá trị. Cần làm rõ phạm vi áp dụng.")
        findings.append(EvidenceFinding(requirement=f"{question} [{attribute}]" if summary else question,
                                        status="conflict" if conflict else "partial" if ambiguous else "supported",
                                        reason="Đối chiếu nguyên văn theo mã đối tượng, thuộc tính, đơn vị và phạm vi."))
        if summary:
            verified_groups.append(VerifiedFactGroup(answer="\n\n".join(lines[first_line:]),
                                                      first_source=first_source, end_source=len(citations),
                                                      finding=findings[-1]))

    if diagnostics:
        evidence("verified", status="accepted", method="typed_fact_verification",
                 candidates=[dict(evidence_source(source), reason="backend_accepted") for source in citations])
    return DocumentChatResponse(answer="\n\n".join(lines), sources=citations,
                                evidence=EvidenceAssessment.from_findings(findings), verified_fact_groups=verified_groups)

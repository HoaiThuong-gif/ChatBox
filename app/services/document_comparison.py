import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

from app.models.chat import DocumentChatResponse, DocumentSource, EvidenceAssessment, EvidenceFinding
from app.services.document_service import NO_EVIDENCE, assess_evidence, conflicting_quantities, normalized_words, search_terms
from app.services.developer_debug import event
from app.services.evidence_facts import FEE_ATTRIBUTE, clauses, requested_fact_attributes
from app.services.evidence_units import QUANTITY_IN_SENTENCE, normalized_quantity

OPERATIONS = {
    "sum": r"^tong\b|\b(?:tinh tong|tong so|tong cong|cong lai)\b",
    "average": r"\b(?:lay trung binh|tinh trung binh(?: cong)?|trung binh cong)\b",
    "difference": r"\b(?:chenh(?: lech)?|khac(?: nhau)?|cao hon|thap hon|hon|kem)\b",
    "collect": r"\b(?:tong hop|liet ke)\b",
    "compare": r"\b(?:so sanh|doi chieu)\b",
}
PREFIX = re.compile(r"^(?:hay )?(?:so sanh|doi chieu|tong hop|liet ke|tinh tong|tong cong|tong|"
                    r"tinh trung binh(?: cong)?|trung binh cong|lay trung binh|tinh chenh lech|chenh lech) ")
SEPARATOR = re.compile(r" (?:va|voi|so voi|khac gi|khac nhau voi) ")
SUFFIX = re.compile(r" (?:(?:la|duoc|tat ca) )?(?:bao nhieu|the nao|khac nhau (?:the nao|ra sao)|"
                    r"chenh(?: lech)?(?: nhau)?(?: bao nhieu)?|hon kem bao nhieu)$")
VALUE = re.compile(
    r"(?<!\w)(\d+(?:[.,]\d+)?)\s*"
    r"(?:/\s*(\d+(?:[.,]\d+)?)(?![\w.,])|(%|đồng|vnd|triệu đồng|nghìn đồng|"
    r"ngày|tuần|tháng|giờ|phút|giây|máy(?: tính)?|phòng|người|sinh viên|học viên|điểm|"
    r"suất|hồ sơ|tín chỉ|bản|mục|kg|km|gb|mb|m²|m2)(?!\w))",
    re.IGNORECASE,
)
SMALL_NUMBERS = {word: Decimal(index) for index, word in enumerate(
    ("không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín", "mười"))}
OPERAND = r"(?:\d{1,15}(?:[.,]\d{1,10})?|" + "|".join(SMALL_NUMBERS) + ")"
LITERAL_MATH = re.compile(
    rf"^\s*(?:(?:tính|what is)\s+)?({OPERAND})\s*(cộng|trừ|nhân|\+|[-−]|[×*])\s*({OPERAND})"
    r"(?:\s+(?:bằng|là)\s+bao nhiêu)?\s*[?=]?\s*$", re.I,
)


def literal_calculation(question: str) -> str | None:
    """Handle only closed arithmetic without an external operand, unit or condition."""
    if not (match := LITERAL_MATH.fullmatch(question.casefold())):
        return None
    one, operation, two = match.groups()
    left, right = (SMALL_NUMBERS[token] if token in SMALL_NUMBERS else Decimal(token.replace(",", "."))
                   for token in (one, two))
    value = left + right if operation in {"cộng", "+"} else (
        left - right if operation in {"trừ", "-", "−"} else left * right)
    return f"{value:f}."


@dataclass(frozen=True)
class Comparison:
    operation: str
    metric: str
    entities: tuple[str, str]
    literal_names: tuple[str, str] = ("", "")
    attributes: tuple[str, str] = ("", "")

    def requirement(self, side: int) -> str:
        return f"{self.attributes[side] or self.metric} cua {self.entities[side]} la bao nhieu?"


def folded(text: str) -> str:
    return " ".join(normalized_words(text))


def operation_for(question: str) -> str | None:
    return next((name for name, pattern in OPERATIONS.items() if re.search(pattern, folded(question))), None)


def fee_requirements(question: str) -> tuple[str, list[str]] | None:
    """Parse a fee list with one explicitly shared owner."""
    raw = question.strip().rstrip("?.")
    if re.search(r"\b(?:neu|khi|tru khi|hoac|va neu|theo)\b", folded(raw)):
        return None
    tail = re.search(r"\s+(?:(?:chênh lệch|chenh lech|là|la)\s+)?(?:bao nhiêu|bao nhieu)$", raw, re.I)
    if not tail:
        return None
    body = raw[:tail.start()]
    body = re.sub(r"^(?:tính|tinh)\s+(?:tổng|tong|chênh lệch|chenh lech)\s+", "", body, flags=re.I)
    prefix = re.fullmatch(r"(.+?)\s+thu\s+(.+)", body, re.I)
    suffix = re.fullmatch(r"(.+?)\s+(?:của|cua)\s+(.+)", body, re.I)
    if prefix:
        owner, items = prefix.groups()
    elif suffix:
        items, owner = suffix.groups()
    else:
        return None
    if not 1 <= len(owner.split()) <= 8 or not search_terms(owner):
        return None
    labels = re.split(r"\s+(?:và|va|and)\s+|\s*,\s*(?:(?:và|va)\s+)?", fold_preserving_commas(items))
    if not 2 <= len(labels) <= 6:
        return None
    matched = [FEE_ATTRIBUTE.fullmatch(label if label.startswith("phi ") else "phi " + label)
               for label in labels]
    if not all(matched) or not labels[0].startswith("phi "):
        return None
    subtypes = [item[1] for item in matched]
    return (owner, [f"phi {subtype}" for subtype in subtypes]) if len(set(subtypes)) == len(subtypes) else None


def fold_preserving_commas(text: str) -> str:
    return ",".join(folded(item) for item in text.split(","))


def comparison_for(question: str) -> Comparison | None:
    operation = operation_for(question)
    if not operation:
        return None
    if operation in {"difference", "sum", "average"} and (request := fee_requirements(question)):
        owner, labels = request
        if len(labels) == 2:
            entity = folded(owner)
            return Comparison(operation, "phi", (entity, entity), attributes=tuple(labels))
        return None
    body = SUFFIX.sub("", PREFIX.sub("", folded(question)))
    metric, connector, entities = body.partition(" cua ")
    from app.services.conversation_context import named_spans
    spans = named_spans(question)
    names = [question[begin:end] for begin, end in spans]
    if not connector and operation == "difference" and len(spans) == 2:
        (first_begin, first_end), (second_begin, second_end) = spans
        if (folded(question[first_end:second_begin]) in {"va", "voi", "so voi"}
                and re.fullmatch(r"chenh(?: lech)?(?: nhau)?(?: bao nhieu)?", folded(question[second_end:]))):
            attribute = folded(question[:first_begin])
            if search_terms(attribute):
                return Comparison(operation, attribute, (folded(names[0]), folded(names[1])), tuple(names))
    metric = re.sub(r"^so (?:luong )?", "", metric)
    sides = SEPARATOR.split(entities, maxsplit=1)
    if not connector or not search_terms(metric) or len(sides) != 2:
        return None
    left, right = (side.removeprefix("cua ").removeprefix(metric + " cua ") for side in sides)
    literals = tuple(next((name for name in reversed(names)
                           if f" {side}".endswith(" " + folded(name))), "") for side in (left, right))
    if left == right or any(not search_terms(side) and not name for side, name in zip((left, right), literals, strict=True)):
        return None
    return Comparison(operation, metric, (left, right), literals)


def quantity_answer(operation: str, quantities: list[tuple[Decimal, str]]) -> str | None:
    if operation == "collect" or len(quantities) != 2:
        return None
    (left, unit), (right, other) = quantities
    if unit != other:
        return "Hai nguồn dùng đơn vị hoặc thang đo khác nhau. Chưa thể tính trực tiếp."
    if operation == "sum":
        label, value = "Tổng", left + right
    elif operation == "average":
        label, value = "Trung bình", (left + right) / 2
    else:
        label, value = "Chênh lệch", abs(left - right)
    unit_text = f"điểm trên thang {unit[1:]}" if unit.startswith("/") else unit
    return f"{label}: {value:f} {unit_text}."


def source_quantity(excerpt: str) -> tuple[Decimal, str] | None:
    # Tính từ số và đơn vị xuất hiện trong nguyên văn. Nếu một đoạn chứa nhiều giá trị, cần khoanh hẹp nguồn.
    values = set()
    for match in VALUE.finditer(excerpt):
        number, scale, unit = match.groups()
        if scale is not None:
            unit = "/" + str(Decimal(scale.replace(",", ".")))
        elif folded(unit) in {"may", "may tinh"}:
            unit = "máy"
        values.add((Decimal(number.replace(",", ".")), unit.casefold()))
    return next(iter(values)) if len(values) == 1 else None


def scoped_candidates(plan: Comparison, side: int, candidates: list[DocumentSource]) -> list[DocumentSource]:
    if plan.attributes[side]:
        return fee_candidates(plan.entities[side], plan.attributes[side], candidates)
    subject = search_terms(plan.entities[side])
    other = search_terms(plan.entities[1 - side]) - subject
    other_tail = plan.entities[1 - side].split()[-1]
    own_name, competing_name = plan.literal_names[side], plan.literal_names[1-side]
    literal_own = own_name and (not subject or folded(own_name) in plan.entities[side].split()[:-1])
    literal_other = competing_name and (other_tail not in search_terms(competing_name)
                                         or other_tail in plan.entities[1-side].split()[:-1])

    def literal(name, text):
        return bool(re.search(r"(?<!\w)" + re.escape(unicodedata.normalize("NFC", name).casefold()) + r"(?!\w)",
                              unicodedata.normalize("NFC", text).casefold()))

    metric = search_terms(plan.metric)
    capacity_target = search_terms(plan.metric.removeprefix("dung luong ")) if plan.metric.startswith("dung luong ") else set()
    duration_target = search_terms(plan.metric.removeprefix("thoi gian ")) if plan.metric.startswith("thoi gian ") else set()
    selected = []
    for source in candidates:
        context = search_terms(f"{source.filename} {source.context}")
        excerpt = search_terms(source.excerpt)
        explicit_subject = literal(own_name, source.excerpt) if literal_own else subject <= excerpt
        context_subject = literal(own_name, source.context) if literal_own else subject <= context
        # An explicit short name may follow the same entity type as the full name in the other operand.
        competing_subject = (other_tail in excerpt if explicit_subject and len(subject) == 1 and other_tail in other
                             else bool(other & excerpt))
        if literal_other:
            competing_subject = literal(competing_name, source.excerpt)
        if (explicit_subject or context_subject) and not competing_subject:
            if metric <= excerpt or (plan.operation in {"collect", "compare"} and metric <= context | excerpt):
                selected.append(source)
            elif capacity_target and capacity_target <= excerpt:
                # Đơn vị dung lượng có thể diễn đạt phần "dung lượng" bị lược trong câu nguồn.
                quantity = source_quantity(source.excerpt)
                if quantity is not None and quantity[1] in {"gb", "mb"}:
                    selected.append(source)
            elif duration_target and duration_target <= excerpt:
                quantity = source_quantity(source.excerpt)
                if quantity is not None and quantity[1] in {"phút", "giờ", "ngày", "tuần", "tháng"}:
                    selected.append(source)
    return selected


def fee_candidates(owner: str, label: str, candidates: list[DocumentSource]) -> list[DocumentSource]:
    required = requested_fact_attributes(label)
    selected = []
    for source in candidates:
        for sentence in clauses(source.excerpt):
            attributes = requested_fact_attributes(sentence)
            # A bare topic or heading cannot scope another entity's fee.
            before_value = folded(sentence.partition(" là ")[0])
            if (attributes != required or not re.search(r"(?<!\w)" + re.escape(folded(owner)) + r"(?!\w)", before_value)
                    or re.search(r"\b(?:neu|khi|tru|chi|cho|tu|sau|truoc|khong|theo|ap dung)\b", folded(sentence))):
                continue
            quantities = list(QUANTITY_IN_SENTENCE.finditer(sentence))
            if len(quantities) == 1 and normalized_quantity(quantities[0])[0] == "currency_vnd":
                selected.append(source.model_copy(update={"excerpt": sentence, "quote": sentence}))
    return selected


def fee_scope(question: str) -> tuple[str, str] | None:
    match = re.fullmatch(r"(phi .+?) cua (.+?) (?:la )?bao nhieu", folded(question))
    if match and FEE_ATTRIBUTE.fullmatch(match[1]):
        return match[2], match[1]
    return None


def numeric_evidence(candidates: list[DocumentSource], *, currency: bool = False) -> DocumentChatResponse:
    facts = {}
    for source in candidates:
        match = QUANTITY_IN_SENTENCE.search(source.excerpt) if currency else None
        quantity = normalized_quantity(match) if match else source_quantity(source.excerpt)
        if quantity is not None:
            facts.setdefault(quantity, source)
    if not facts:
        return DocumentChatResponse(answer=NO_EVIDENCE)
    if len(facts) > 1:
        sources = list(facts.values())
        comparable = conflicting_quantities(sources, sources)
        reply = DocumentChatResponse(answer="Có nhiều giá trị khác nhau cho vế này. Cần làm rõ điều kiện.",
                                     sources=comparable or sources)
        return assess_evidence(reply, "", "conflict" if comparable else "partial",
                               "Các giá trị trái nhau trong cùng phạm vi." if comparable else
                               "Chưa xác minh các giá trị cùng đơn vị và điều kiện áp dụng.")
    source = next(iter(facts.values()))
    return DocumentChatResponse(answer=source.excerpt, sources=[source])


def combine_evidence(plan: Comparison, results: list[DocumentChatResponse]) -> DocumentChatResponse:
    lines, sources, quantities, findings = [], [], [], []
    for index, result in enumerate(results, 1):
        lines.append(f"Nguồn cho vế {index}\n{result.answer or NO_EVIDENCE}")
        sources.extend(result.sources)
        requirement = plan.requirement(index - 1) if any(plan.attributes) else f"{plan.metric} — {plan.entities[index - 1]}"
        if result.evidence:
            findings.extend(item.model_copy(update={"requirement": requirement}) for item in result.evidence.findings)
        else:
            findings.append(EvidenceFinding(requirement=requirement, status="supported" if result.sources else "missing",
                                            reason="Đoạn nguồn ghi trực tiếp giá trị." if result.sources else
                                                   "Chưa xác minh được giá trị cho đối tượng này."))
        # Chỉ tính toán khi mỗi vế có đúng một giá trị được xác minh.
        values = {source_quantity(quote) for quote in result.answer.split("\n\n") if quote}
        if len(values) == 1 and None not in values and (not result.evidence or result.evidence.status == "sufficient"):
            quantities.append(next(iter(values)))
    if plan.operation in {"sum", "average", "difference", "compare"}:
        if any(plan.attributes) and len(quantities) == 2 and quantities[0][1] != quantities[1][1]:
            # The fee plan admits only VND quantities. Convert equivalent units for arithmetic.
            normalized = [normalized_quantity(QUANTITY_IN_SENTENCE.search(result.answer)) for result in results]
            quantities = [(value, "đồng") for _, value in normalized]
        calculation = quantity_answer(plan.operation, quantities)
        event("calculation", method="verified_operands", operation=plan.operation,
              operands=[{"value": str(value), "unit": unit} for value, unit in quantities],
              result=calculation)
        if calculation or plan.operation != "compare":
            lines.append(calculation or "Chưa đủ hai giá trị có đơn vị rõ ràng để tính.")
            findings.append(EvidenceFinding(requirement="Phép tính hoặc đối chiếu",
                                            status="supported" if calculation else "missing",
                                            reason="Đã đối chiếu hai giá trị cùng đơn vị bằng Decimal." if calculation else
                                                   "Cần hai giá trị đã xác minh có cùng đơn vị."))
    return DocumentChatResponse(answer="\n\n".join(lines), sources=sources,
                                evidence=EvidenceAssessment.from_findings(findings))

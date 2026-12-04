import re
from dataclasses import dataclass
from decimal import Decimal

from app.models.chat import DocumentChatResponse, DocumentSource, EvidenceAssessment, EvidenceFinding
from app.services.document_service import NO_EVIDENCE, assess_evidence, conflicting_quantities, normalized_words, search_terms

OPERATIONS = {
    "sum": r"\b(?:tinh tong|tong so|tong cong|cong lai)\b",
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


@dataclass(frozen=True)
class Comparison:
    operation: str
    metric: str
    entities: tuple[str, str]


def folded(text: str) -> str:
    return " ".join(normalized_words(text))


def operation_for(question: str) -> str | None:
    return next((name for name, pattern in OPERATIONS.items() if re.search(pattern, folded(question))), None)


def comparison_for(question: str) -> Comparison | None:
    operation = operation_for(question)
    if not operation:
        return None
    body = SUFFIX.sub("", PREFIX.sub("", folded(question)))
    metric, connector, entities = body.partition(" cua ")
    metric = re.sub(r"^so (?:luong )?", "", metric)
    sides = SEPARATOR.split(entities, maxsplit=1)
    if not connector or not search_terms(metric) or len(sides) != 2:
        return None
    left, right = (side.removeprefix("cua ").removeprefix(metric + " cua ") for side in sides)
    if not search_terms(left) or not search_terms(right) or left == right:
        return None
    return Comparison(operation, metric, (left, right))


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
    subject = search_terms(plan.entities[side])
    other = search_terms(plan.entities[1 - side]) - subject
    metric = search_terms(plan.metric)
    selected = []
    for source in candidates:
        context = search_terms(f"{source.filename} {source.context}")
        excerpt = search_terms(source.excerpt)
        if (subject <= excerpt or subject <= context) and not other.intersection(excerpt):
            if metric <= excerpt or (plan.operation in {"collect", "compare"} and metric <= context | excerpt):
                selected.append(source)
    return selected


def numeric_evidence(candidates: list[DocumentSource]) -> DocumentChatResponse:
    facts = {}
    for source in candidates:
        quantity = source_quantity(source.excerpt)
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
        requirement = f"{plan.metric} — {plan.entities[index - 1]}"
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
        calculation = quantity_answer(plan.operation, quantities)
        if calculation or plan.operation != "compare":
            lines.append(calculation or "Chưa đủ hai giá trị có đơn vị rõ ràng để tính.")
            findings.append(EvidenceFinding(requirement="Phép tính hoặc đối chiếu",
                                            status="supported" if calculation else "missing",
                                            reason="Đã đối chiếu hai giá trị cùng đơn vị bằng Decimal." if calculation else
                                                   "Cần hai giá trị đã xác minh có cùng đơn vị."))
    return DocumentChatResponse(answer="\n\n".join(lines), sources=sources,
                                evidence=EvidenceAssessment.from_findings(findings))

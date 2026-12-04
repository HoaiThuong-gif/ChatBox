import re
from decimal import Decimal

from app.models.chat import DocumentChatResponse, DocumentSource, EvidenceAssessment, EvidenceFinding
from app.services.document_comparison import operation_for, quantity_answer
from app.services.document_service import normalized_words

SCOPE_LABELS = {"truong": "Cấp Trường", "khoa_vien": "Cấp Khoa/Viện"}
SCOPE_WORD = r"\s+(truong|khoa(?: vien)?|vien)\b"
SCOPE = re.compile(r"\b(?:cap|va|voi|khac|o|thuoc)" + SCOPE_WORD)
TITLE_SCOPE = re.compile(r"\bcap" + SCOPE_WORD)
ACADEMIC_SCORE = re.compile(
    r"^(?:diem (?:hoc tap trung binh|trung binh (?:hoc tap|nam hoc)|tong ket trung binh)|gpa)\b"
)
SCALED_NUMBER = re.compile(r"(?<!\d)(\d{1,3}(?:[.,]\d+)?)\s*/\s*(\d{1,3}(?:[.,]\d+)?)(?!\d)")
OTHER_SCORE = re.compile(r"\b(ngoai ngu|tieng anh|ren luyen|hoc phan|nghien cuu)\b")
STUDENT_AWARD = re.compile(r"\b(?:sv\s*5\s*t|sinh vien (?:5|nam) tot)\b")
ASKS_ELIGIBILITY = re.compile(r"\bco (?:dap ung|dat|du dieu kien)\b")


def words(text: str) -> str:
    return " ".join(normalized_words(text))


def scopes_in(text: str, pattern=SCOPE) -> list[str]:
    return list(dict.fromkeys(
        "truong" if match.group(1) == "truong" else "khoa_vien" for match in pattern.finditer(words(text))
    ))


def score_scopes(question: str) -> list[str]:
    text = words(question)
    if not re.search(r"\b(?:gpa|diem (?:hoc tap|trung binh|binh quan|tong ket))\b", text):
        return []
    if OTHER_SCORE.search(text):
        return []
    return scopes_in(question) or (list(SCOPE_LABELS) if re.search(r"\b(hai cap|ca hai cap)\b", text) else [])


def scope_for_source(source: dict) -> str | None:
    # Cấp áp dụng là thuộc tính của tiêu đề tài liệu. Phần nội dung có thể nhắc các cấp khác.
    title = scopes_in(source["source"], TITLE_SCOPE)
    if len(title) == 1:
        return title[0]
    heading = scopes_in(source.get("heading") or "", TITLE_SCOPE)
    return heading[0] if len(heading) == 1 else None


def score_value(text: str, question: str) -> tuple[Decimal, Decimal] | None:
    normalized = words(text)
    if not ACADEMIC_SCORE.match(normalized):
        return None
    value = SCALED_NUMBER.search(text)
    if value is None or not re.search(r"\b(dat tu|toi thieu|it nhat)\b", words(text[:value.start()])):
        return None
    if OTHER_SCORE.search(words(text[:value.start()])):
        return None
    if re.search(r"\b(tich luy|toan khoa)\b", words(question)) and not re.search(
        r"\b(tich luy|toan khoa)\b", words(text[:value.start()])
    ):
        return None
    score, scale = (Decimal(number.replace(",", ".")) for number in value.groups())
    return (score, scale) if 0 <= score <= scale and scale > 0 else None


def answer_scoped_scores(question: str, scopes: list[str], rows: list[dict]) -> DocumentChatResponse:
    # Mỗi vế phải có cả đúng cấp lẫn đúng loại điểm trong cùng nguồn. Không dùng lời đoán của mô hình.
    found = {scope: {} for scope in scopes}
    asks_student_award = STUDENT_AWARD.search(words(question))
    for row in rows:
        scope = scope_for_source(row)
        if scope not in found:
            continue
        if asks_student_award and not STUDENT_AWARD.search(words(f"{row['source']} {row.get('heading') or ''}")):
            continue
        value = score_value(row["text"], question)
        if value is not None:
            found[scope].setdefault(value, DocumentSource(
                filename=row["source"], excerpt=row["text"], page=row["page"], page_end=row.get("page_end"),
                memory_id=row.get("memory_id"), chunk_id=row.get("chunk_id"), document_id=row.get("document_id"),
                document_revision=row.get("document_revision"), processing_key=row.get("processing_key"),
            ))

    lines, sources, values, findings = [], [], [], []
    supplied = SCALED_NUMBER.findall(question) if ASKS_ELIGIBILITY.search(words(question)) else []
    candidate = tuple(Decimal(number.replace(",", ".")) for number in supplied[0]) if len(supplied) == 1 else None
    for scope in scopes:
        label = SCOPE_LABELS[scope]
        matches = found[scope]
        if not matches:
            lines.append(f"{label}: Không đủ thông tin trong tài liệu.")
            findings.append(EvidenceFinding(requirement=label, status="missing",
                                            reason="Chưa tìm được mức điểm đúng cấp và tiêu chí được hỏi."))
            continue
        if len(matches) != 1:
            lines.append(f"{label}: Các nguồn nêu mức điểm khác nhau. Chưa đủ căn cứ chọn một ngưỡng.")
            sources.extend(matches.values())
            findings.append(EvidenceFinding(requirement=label, status="conflict",
                                            reason="Các nguồn đúng phạm vi nêu các ngưỡng điểm khác nhau."))
            continue
        (score, scale), source = next(iter(matches.items()))
        threshold = f"{label}: tối thiểu {score}/{scale} ({source.filename})."
        if candidate and candidate[1] == scale and 0 <= candidate[0] <= scale:
            result = "đáp ứng" if candidate[0] >= score else "không đáp ứng"
            threshold += f" Điểm {candidate[0]}/{scale} {result} riêng tiêu chí điểm học tập."
        lines.append(threshold)
        sources.append(source)
        values.append((score, scale))
        valid_scale = not ASKS_ELIGIBILITY.search(words(question)) or (
            candidate is not None and candidate[1] == scale and 0 <= candidate[0] <= scale
        )
        if not valid_scale:
            lines.append(f"{label}: Cần làm rõ giá trị và thang điểm để đánh giá khả năng đáp ứng.")
        findings.append(EvidenceFinding(requirement=label, status="supported" if valid_scale else "partial",
                                        reason="Nguồn ghi đúng cấp, tiêu chí và mức điểm." if valid_scale else
                                               "Đã tìm được ngưỡng điểm. Thang điểm hoặc giá trị cần làm rõ."))
    operation = operation_for(question)
    if len(scopes) == 2 and operation in {"difference", "sum", "average", "compare"}:
        computed = quantity_answer(operation, [(value, f"/{scale}") for value, scale in values])
        lines.append(computed or "Chưa đủ nguồn để tính.")
        findings.append(EvidenceFinding(requirement="Phép tính hoặc đối chiếu",
                                        status="supported" if computed else "missing",
                                        reason="Đã đối chiếu hai giá trị cùng thang bằng Decimal." if computed else
                                               "Cần hai giá trị đã xác minh trên cùng thang điểm."))
    scales = {str(scale) for _, scale in values}
    return DocumentChatResponse(answer="\n\n".join(lines), sources=sources,
                                evidence=EvidenceAssessment.from_findings(findings),
                                verified_scale=next(iter(scales)) if len(scales) == 1 and len(values) == len(scopes) else None)

"""Resolve conversational actions separately from the evidence used to answer them."""
import json
import re
from dataclasses import dataclass

from app.models.chat import DocumentChatResponse, DocumentSource, EvidenceAssessment
from app.repositories.semantic_cache_repository import sources_live
from app.services.conversation_context import FOLLOW_UP, SHORT_REFERENCE, folded
from app.services.document_service import normalize_excerpt
from app.services.developer_debug import event


@dataclass(frozen=True)
class Request:
    kind: str = "NEW_QUESTION"
    action: str = "ask"
    point: int | None = None


def classify(question: str) -> Request:
    text = folded(question)
    text = re.sub(r"^(?:hay |vui long |ban |cho toi )+", "", text)
    text = re.sub(r"(?: di| nhe| voi| giup toi| cho toi| duoc khong)+$", "", text)
    if re.fullmatch(r"(?:cu |hay )?(?:doan|uoc chung|uoc luong)(?: thu| dai| xem)*", text):
        return Request("FOLLOW_UP","guess")
    point = re.fullmatch(r"(?:(?:giai thich|noi ro|noi ky|lam ro|chi tiet)(?: ky| chi tiet| hon| ve)* )?"
                         r"(?:y|muc|dieu kien|phan) (?:thu |so )?(\d+|mot|hai|ba|tu|bon|nam)(?: la gi| nghia la gi)?", text)
    if point:
        value = point[1]
        return Request("FOLLOW_UP","point",int(value) if value.isdecimal() else
                       {"mot":1,"hai":2,"ba":3,"tu":4,"bon":4,"nam":5}[value])
    if re.fullmatch(r"(?:chuyen|viet|trinh bay|ke|lap|tao|dua)(?: cau tra loi tren| lai)?(?: thanh| duoi dang)? bang", text):
        return Request("TRANSFORM","table")
    if re.fullmatch(r"(?:tom tat|rut gon|viet ngan|tra loi ngan gon|ngan gon)(?: hon| lai| cau tren| cau tra loi tren)*",text):
        return Request("TRANSFORM","summary")
    if re.fullmatch(r"(?:liet ke|chia|tach|trinh bay)(?: lai)? (?:thanh |theo |duoi dang )?(?:danh sach|tung y|cac y|gach dau dong)",text):
        return Request("TRANSFORM","list")
    if re.fullmatch(r"(?:tra loi |noi |viet |giai thich |trinh bay )?(?:chi tiet|ro|ky|cu the|de hieu|day du)(?: hon| them| lai| ve cau vua roi| cau truoc| y tren)*|giai thich (?:them|lai)",text):
        return Request("TRANSFORM","expand")
    if re.fullmatch(r"(?:nguon|thong tin nay|thong tin do|noi dung nay|cau nay)(?: nam)? (?:o dau|o trang nao|tu dau)|trang nao|nguon dau", text):
        return Request("FOLLOW_UP","source")
    if re.fullmatch(r"(?:tai sao|vi sao)(?: lai)?(?: nhu vay| vay| the)?",text):
        return Request("FOLLOW_UP","why")
    if FOLLOW_UP.search(text) or (len(text.split()) <= 5 and SHORT_REFERENCE.search(text)):
        return Request("FOLLOW_UP","ask")
    return Request()


def missing(message, *, clarify=False):
    return DocumentChatResponse(answer=message, answer_origin="insufficient",
                                clarification=message if clarify else None)


def previous_evidence(repo, previous, revision, rule_revision, scope):
    if (not previous or previous["answer_origin"] != "memory" or previous["memory_revision"] != revision
            or previous["rule_revision"] != rule_revision or json.loads(previous["scope_json"] or "[]") != scope
            or not previous["assessment_json"]):
        return None
    assessment = EvidenceAssessment.model_validate_json(previous["assessment_json"])
    if assessment.status != "sufficient":
        return None
    sources = [DocumentSource.model_validate(s) for s in json.loads(previous["sources_json"])]
    reply = DocumentChatResponse(answer="", sources=sources, evidence=assessment, answer_origin="memory")
    with repo.connect() as db:
        if not sources_live(db,reply):
            return None
    return reply


def lines(reply):
    result = []
    for source in reply.sources:
        text = normalize_excerpt(source.excerpt)
        for quote in (source.quote or "").split("\n\n"):
            if quote and normalize_excerpt(quote) in text and quote not in result:
                result.append(quote)
    return result


def sections(quotes):
    # Keep numbers, conditions and negations attached to their original phrases.
    parts = []
    for quote in quotes:
        parts.extend(x.strip() for x in re.split(
            r";\s+|(?<=[.!?])\s+(?=[A-ZÀ-ÝĐ])|(?:,\s+|\s+và\s+)(?=(?:không có|phải|có|đạt|được phép|bắt buộc)\b)",
            quote) if x.strip())
    return list(dict.fromkeys(parts))


def render(reply, request, *, verbatim=False):
    if reply.answer_origin != "memory":
        return reply
    quotes = lines(reply)
    if not quotes:
        if verbatim or request.action != "ask":
            return missing("Chưa xác minh được câu trích nguyên văn cho yêu cầu này.")
        return reply
    items = sections(quotes)
    action = request.action
    if action == "point":
        if not 1 <= request.point <= len(items):
            return missing(f"Mình xác định được {len(items)} ý. Bạn muốn xem ý nào?", clarify=True)
        item = items[request.point-1]
        reply.answer = f"Ý {request.point} — {item}"
        if not verbatim:
            period = re.search(r"\b(?:trong|vào|kể từ|trước ngày|sau ngày) (?:học kỳ|năm|tháng|ngày|khóa)\b[^.,;]*", item, re.I)
            if period:
                reply.answer += "\nPhạm vi thời gian được nêu: “" + period[0] + "”."
            reply.answer += "\n\n" + location(reply)
    elif action == "table":
        reply.answer = "STT | Nội dung theo tài liệu\n--- | ---\n" + "\n".join(
            f"{n} | " + item.replace("\n"," ") for n,item in enumerate(items,1))
    elif action == "source":
        reply.answer = location(reply)
    elif action == "summary":
        reply.answer = " ".join(quotes)
    elif action == "list":
        reply.answer = "\n".join("• " + item for item in items)
    elif action == "why":
        if not any(re.search(r"\b(?:vì|do|bởi|nhằm|nguyên nhân|lý do|để)\b", q, re.I) for q in quotes):
            return missing("Chưa tìm thấy lời giải thích nguyên nhân trong nguồn đã kiểm tra.")
        reply.answer = "\n\n".join(quotes)
    elif action == "expand":
        reply.answer = "\n".join(f"{n}. {value}" for n,value in enumerate(items,1))
        reply.answer += "\n\n" + location(reply)
        if len(items) == 1:
            reply.answer += "\nChưa xác minh được chi tiết bổ sung cho câu hỏi này."
    elif verbatim:
        reply.answer = "\n\n".join(quotes)
    event("document_presentation", action=action, sections=len(items), verbatim=verbatim)
    return reply


def location(reply):
    return "\n".join(dict.fromkeys("Nguồn: " + s.filename + (f", trang {s.page}" if s.page else "")
                                   for s in reply.sources))

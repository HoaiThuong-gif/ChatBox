import json
import re

from app.models.chat import DocumentChatResponse, DocumentSource
from app.repositories.chat_repository import ChatRepository
from app.services.document_chunks import heading_level
from app.services.document_service import normalized_words, search_terms

SMALL_NUMBERS = {"mot": 1, "hai": 2, "ba": 3, "bon": 4, "nam": 5, "sau": 6,
                 "bay": 7, "tam": 8, "chin": 9, "muoi": 10}
AMOUNT = "|".join(SMALL_NUMBERS)
LIST_REQUEST = re.compile(
    rf"\bliet ke (?:(cac|toan bo|\d{{1,2}}|{AMOUNT}) )?(?:nhom )?(.+?)\s+(?:cua|trong|theo)\s+(.+)"
)


def outline_request(question: str) -> tuple[set[str], set[str], int | None] | None:
    request = " ".join(normalized_words(question))
    match = LIST_REQUEST.search(request)
    if not match:
        return None
    amount, label, target = match.groups()
    count = int(amount) if amount and amount.isdecimal() and len(amount) <= 2 else SMALL_NUMBERS.get(amount)
    label_terms, target_terms = search_terms(label), search_terms(target)
    return (label_terms, target_terms, count) if label_terms and len(target_terms) >= 2 else None


def answer_outline(repo: ChatRepository, question: str, attachments: list[dict],
                   matches: list[dict]) -> DocumentChatResponse | None:
    plan = outline_request(question)
    if plan is None:
        return None
    labels, target, count = plan
    sources = {}
    for row in matches:
        if row.get("processing_key"):
            sources.setdefault(row["processing_key"], (row["source"], row.get("heading") or "", row["memory_id"]))
    for attachment in attachments:
        sources[attachment["processing_key"]] = (attachment["filename"], attachment["heading"], None)
    ranked = sorted(sources.items(), key=lambda item: -len(target & search_terms(" ".join(item[1][:2]))))
    best = None
    for key, (filename, title, memory_id) in ranked:
        document_terms = search_terms(f"{filename} {title}")
        ownership = len(target & document_terms)
        if ownership < max(2, (len(target) + 1) // 2) or not {term for term in target if term.isdecimal()} <= document_terms:
            continue
        if best and ownership < best[0]:
            break
        data = repo.get_processed_document(key)
        if data is None or data["review_reason"]:
            continue
        pages = json.loads(data["pages_json"]) if data["pages_json"] is not None else [data["extracted_text"]]
        reports = json.loads(data["report_json"] or "null")
        groups = {}
        for page, text in enumerate(pages, 1 if data["pages_json"] is not None else 0):
            if reports is not None and reports[page - 1]["status"] != "ok":
                continue
            for raw in text.splitlines():
                line = raw.strip()
                heading = heading_level(line)
                if heading and labels <= search_terms(heading[1]):
                    groups.setdefault(heading[0], {}).setdefault(" ".join(normalized_words(line)), DocumentSource(
                        filename=filename, excerpt=line, page=page or None, memory_id=memory_id,
                    ))
        for level, headings in sorted(groups.items()):
            if len(headings) < 2 or (count is not None and len(headings) != count):
                continue
            if best is None or (ownership, -level) > (best[0], best[1]):
                best = ownership, -level, list(headings.values())
            break
    if best is None:
        return None
    citations = best[2]
    return DocumentChatResponse(answer="\n".join(f"- {source.excerpt}" for source in citations), sources=citations)

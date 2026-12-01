import json
import re
from hashlib import sha256

from app.models.chat import DocumentChatResponse, DocumentRead, DocumentSection, DocumentSource, SavedReply
from app.repositories.chat_repository import ChatRepository
from app.repositories.memory_repository import MemoryRepository, memory_lock
from app.services.document_comparison import comparison_for, combine_evidence, numeric_evidence, scoped_candidates
from app.services.document_service import (
    NO_EVIDENCE,
    EVIDENCE_BATCH_SIZE, MAX_CANDIDATES, MAX_UPLOAD_BYTES, DocumentChunk, answer_from_sources,
    find_relevant_chunks, is_summary_request, normalized_words, search_terms, split_text,
)
from app.services.ollama_service import OllamaService
from app.services.scoped_scores import answer_scoped_scores, score_scopes
from app.services.storage_service import (
    answer_cache_key, document_memory_item, extraction_warning, prepare_document, store_document,
)

MAX_FILES = 4
FILE_COMMAND = re.compile(
    r"^(?:(?:hãy|hay)\s+)?(?:học|hoc|ghi nhớ|ghi nho|nhớ|nho)\s+"
    r"(?:(?:nội dung|noi dung)\s+)?(?:cái này|cai nay|(?:tài liệu|tai lieu|tệp|tep|file)"
    r"(?:\s+(?:này|nay|đính kèm|dinh kem))?)[.!\s]*$",
    re.IGNORECASE,
)
NOTE_COMMAND = re.compile(
    r"^(?:(?:hãy|hay)\s+)?(?:ghi nhớ rằng|ghi nho rang|nhớ rằng|nho rang|học thông tin sau|hoc thong tin sau)"
    r"(?=[:：\s]|$)[\s:：,-]*(.*)$", re.IGNORECASE | re.DOTALL,
)
READ_COMMAND = re.compile(
    r"(?:(?:hay|vui long|ban co the) )?"
    r"(?:doc(?: nguyen van)?(?: giup (?:toi|minh|em))?|(?:hien thi|cho (?:toi|minh|em) xem)"
    r"(?: (?:toan bo )?noi dung)?) "
    r"(?:(?:nguyen van|toan bo) )?(?:noi dung )?(?:cua )?"
    r"(?:cai nay|(?:tai lieu|tep|file)(?: nay| dinh kem| nay dinh kem)?)"
    r"(?: giup (?:toi|minh|em))?(?: duoc khong| nhe)?"
)
QUESTION_PHRASE = re.compile(r"\b(bao nhieu|la gi|the nao|o dau|khi nao|tai sao|nhu the nao|gom nhung gi)\b")


def read_attachment(repo: ChatRepository, document_id: int, filename: str | None = None,
                    *, full_text: bool = False) -> dict:
    with repo.connect() as db:
        document = dict(repo.require_document(db, document_id))
        processed = db.execute("SELECT * FROM document_texts WHERE processing_key = ?",
                               (document["processing_key"],)).fetchone()
    document["document_id"] = document["id"]
    document["filename"] = filename or document["filename"]
    document["review_reason"] = MemoryRepository(repo).document_review(document["processing_key"]) or extraction_warning(processed)
    document["heading"] = processed["extracted_text"][:1000]
    if full_text:
        document["sections"] = (
            [DocumentSection(text=text, page=page) for page, text in enumerate(json.loads(processed["pages_json"]), 1)]
            if processed["pages_json"] is not None else [DocumentSection(text=processed["extracted_text"])]
        )
    else:
        document["chunks"] = [DocumentChunk(**item) for item in json.loads(processed["chunks_json"])]
    return document


def reprocess_memory(repo: ChatRepository, memory_id: int) -> dict:
    memory = MemoryRepository(repo)
    original = memory.reprocess_source(memory_id)
    processed, item = None, None
    try:
        if not original["storage_name"]:
            raise ValueError("Không tìm thấy tệp gốc để xử lý lại.")
        path = repo.uploads / original["storage_name"]
        if path.stat().st_size > MAX_UPLOAD_BYTES:
            raise ValueError("Tệp gốc vượt quá giới hạn 5 MB.")
        content = path.read_bytes()
        if sha256(content).hexdigest() != original["content_sha256"]:
            raise ValueError("Tệp gốc đã thay đổi trên đĩa. Hãy đính kèm bản mới.")
        # Dùng đuôi của tệp lưu trên máy chủ để đọc, kể cả khi tên trong Memory đã đổi.
        processed = prepare_document(path.name, content)
        warning = extraction_warning(processed)
        if not warning:
            chunks = [DocumentChunk(**chunk) for chunk in json.loads(processed["chunks_json"])]
            item = document_memory_item(original["source"], processed["processing_key"], chunks)
    except OSError:
        warning = "Không đọc được tệp gốc trên máy chủ."
    except ValueError as error:
        warning = str(error)
    memory.finish_reprocessing(memory_id, original, processed, item, warning)
    return memory.get_item(memory_id)


def sync_legacy_documents(repo: ChatRepository) -> None:
    memory = MemoryRepository(repo)
    for document_id in memory.pending_imports():
        attachment = read_attachment(repo, document_id)
        if attachment["chunks"] or attachment["review_reason"]:
            item = document_memory_item(attachment["filename"], attachment["processing_key"], attachment["chunks"],
                                        attachment["review_reason"])
            memory.finish_import(document_id, item)


def memory_entry(source: str, kind: str, signature: str, chunks: list[DocumentChunk]) -> dict:
    return {
        "source": source,
        "kind": kind,
        "fingerprint": sha256(f"{kind}:{signature}".encode("utf-8")).hexdigest(),
        "chunks": [(chunk, " ".join(normalized_words(f"{source} {chunk.context} {chunk.text}"))) for chunk in chunks],
    }


def match_sources(question: str, attachments: list[dict], saved: list[dict]) -> list[DocumentSource]:
    source_by_chunk = {}
    chunks_by_file = []
    for item in attachments:
        file_chunks = []
        for chunk in item["chunks"]:
            candidate = DocumentChunk(chunk.text, chunk.page, f"{item['filename']} {chunk.context}")
            file_chunks.append(candidate)
            source_by_chunk.setdefault(candidate, DocumentSource(
                filename=item["filename"], excerpt=chunk.text, page=chunk.page, context=candidate.context,
            ))
        chunks_by_file.append(file_chunks)
    for item in saved:
        chunk = DocumentChunk(item["text"], item["page"], f"{item['source']} {item['context']}")
        source_by_chunk.setdefault(chunk, DocumentSource(
            filename=item["source"], excerpt=item["text"], page=item["page"], memory_id=item["memory_id"],
            context=chunk.context,
        ))
    if attachments and is_summary_request(question):
        # Lấy mẫu xuyên suốt tài liệu để phần đầu hành chính không chiếm hết ngữ cảnh.
        files = [file for file in chunks_by_file if file]
        per_file = EVIDENCE_BATCH_SIZE // max(1, len(files))
        selected = [file[(2 * slot + 1) * len(file) // (2 * min(per_file, len(file)))]
                    for file in files for slot in range(min(per_file, len(file)))]
        return [source_by_chunk[chunk] for chunk in dict.fromkeys(selected)]
    ranked = [source_by_chunk[chunk] for chunk in find_relevant_chunks(question, list(source_by_chunk), limit=None)]
    # Dành chỗ cho đoạn tốt nhất của từng nguồn trước khi bổ sung đoạn cùng tài liệu.
    primary = {}
    extra = []
    for source in ranked:
        key = source.memory_id if source.memory_id is not None else source.filename
        if key in primary:
            extra.append(source)
        else:
            primary[key] = source
    if len(primary) > EVIDENCE_BATCH_SIZE:
        return list(primary.values())
    limit = EVIDENCE_BATCH_SIZE if len(primary) > 1 else MAX_CANDIDATES
    return [*primary.values(), *extra][:limit]


def grounded_answer(question: str, attachments: list[dict], matches: list[dict],
                    ollama: OllamaService, recall=None) -> DocumentChatResponse:
    scopes = score_scopes(question)
    if scopes and not is_summary_request(question):
        rows = [{"source": item["filename"], "heading": item["heading"], "text": chunk.text, "page": chunk.page}
                for item in attachments for chunk in item["chunks"]]
        return answer_scoped_scores(question, scopes, [*matches, *rows])
    plan = comparison_for(question) if not is_summary_request(question) else None
    if plan:
        results = []
        for side, entity in enumerate(plan.entities):
            subquestion = f"{plan.metric} cua {entity} la gi?"
            saved = recall(search_terms(subquestion))[1] if recall else matches
            candidates = scoped_candidates(plan, side, match_sources(subquestion, attachments, saved))
            result = numeric_evidence(candidates) if plan.operation != "collect" else None
            if result is None or (result.answer == NO_EVIDENCE and plan.operation in {"compare", "difference"}):
                result = answer_from_sources(subquestion, candidates, ollama)
            results.append(result)
        return combine_evidence(plan, results)
    return answer_from_sources(question, match_sources(question, attachments, matches), ollama)


def evidence_questions(question: str) -> list[str]:
    # Giữ câu so sánh trong một lượt. Các câu hỏi độc lập được xác minh và báo thiếu riêng.
    if is_summary_request(question):
        return [question]
    parts = []
    for text in re.split(r"(?<=\?)\s*|[;\n]+", question):
        start = 0
        for match in re.finditer(r"\s+(?:v[àa]|c[òo]n)\s+", text, re.IGNORECASE):
            left, right = text[start:match.start()], text[match.end():]
            if all(QUESTION_PHRASE.search(" ".join(normalized_words(side))) for side in (left, right)):
                parts.append(left.strip())
                start = match.end()
        if text[start:].strip():
            parts.append(text[start:].strip())
    return parts or [question]


def send_turn(repo: ChatRepository, ollama: OllamaService, conversation_id: int, question: str,
              mode: str, uploads: list[tuple[str, bytes]], document_ids: list[int]) -> SavedReply:
    repo.get_chat_context(conversation_id)
    memory = MemoryRepository(repo)
    note = NOTE_COMMAND.fullmatch(question)
    wants_learn = FILE_COMMAND.fullmatch(question) is not None
    wants_read = READ_COMMAND.fullmatch(" ".join(normalized_words(question))) is not None
    if note and not note[1].strip():
        raise ValueError("Hãy viết nội dung muốn ghi nhớ sau lệnh.")
    if wants_learn and not (uploads or document_ids):
        raise ValueError("Chưa học được. Hãy đính kèm tài liệu cùng lệnh học.")
    if wants_read and not (uploads or document_ids):
        raise ValueError("Hãy đính kèm tệp cần đọc.")

    attachments = [read_attachment(repo, document_id, full_text=wants_read)
                   for document_id in dict.fromkeys(document_ids)]
    for filename, content in uploads:
        stored = store_document(repo, filename, content, reuse=True, learn=not wants_learn,
                                conversation_id=conversation_id)
        attachment = read_attachment(repo, stored["id"], filename, full_text=wants_read)
        attachment["review_reason"] = stored["review_reason"] or attachment["review_reason"]
        if not any(item["document_id"] == attachment["document_id"] and item["filename"] == filename for item in attachments):
            attachments.append(attachment)

    learned = []
    warnings = [f"{item['filename']} — {item['review_reason']}" for item in attachments if item["review_reason"]]
    trusted = [item for item in attachments if not item["review_reason"]]
    if wants_learn:
        learned = [document_memory_item(item["filename"], item["processing_key"], item["chunks"],
                                        item["review_reason"]) for item in attachments]
    if note:
        body = note[1].strip()
        if not any(character.isalnum() for character in body):
            raise ValueError("Nội dung ghi nhớ cần có chữ hoặc số.")
        learned.append(memory_entry(f"Hội thoại #{conversation_id}", "note", body, split_text(body)))

    cache_key, cached, revision = None, None, None
    documents = []
    if wants_learn or learned:
        reply = DocumentChatResponse(answer="\n".join(warnings))
    elif wants_read:
        # Luồng đọc lấy văn bản đã trích xuất, không dùng đoạn tìm kiếm hay gọi Qwen.
        documents = [DocumentRead(filename=item["filename"], sections=item["sections"],
                                  review_reason=item["review_reason"]) for item in attachments]
        reply = DocumentChatResponse(answer="")
    elif mode == "grounded" or attachments:
        parts = evidence_questions(question)
        revision = memory.current_revision()
        signature = json.dumps([mode, [(item["document_id"], item["revision"], item["filename"])
                                       for item in attachments]], ensure_ascii=False)
        cache_key = answer_cache_key(question, signature, revision) if not warnings else None
        # Không gửi nguồn Memory đã bị xóa giữa bước tìm kiếm và bước gọi Ollama.
        with memory_lock:
            memory.verify_revision(revision)
            cached = memory.cached(conversation_id, cache_key)
            if cached:
                reply = DocumentChatResponse.model_validate_json(cached)
            else:
                answers = []
                for part in parts:
                    terms = search_terms(part)
                    if score_scopes(part):
                        terms |= {"diem", "hoc", "tap", "trung", "binh"}
                    _, matches = memory.recall(terms) if mode == "grounded" else (None, [])
                    recall = memory.recall if mode == "grounded" else None
                    answers.append(grounded_answer(part, trusted, matches, ollama, recall))
                if len(answers) == 1:
                    reply = answers[0]
                else:
                    reply = DocumentChatResponse(
                        answer="\n\n".join(f"{part}\n{answer.answer}" for part, answer in zip(parts, answers)),
                        sources=[source for answer in answers for source in answer.sources],
                    )
                if warnings:
                    reply.answer += "\n\nTài liệu cần kiểm tra trước khi hỏi đáp.\n" + "\n".join(warnings)
    else:
        reply = DocumentChatResponse(answer=ollama.generate_reply(question))
    memory.save_turn(conversation_id, question, reply, attachments, revision, cache_key, learned, documents)
    return SavedReply(answer=reply.answer, sources=reply.sources, attachments=attachments, cached=bool(cached),
                      read_documents=documents)

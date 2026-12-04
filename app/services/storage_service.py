import json
from collections.abc import Callable
from dataclasses import asdict
from hashlib import sha256
from pathlib import PurePosixPath

from app.models.chat import DocumentChatResponse, EvidenceReply, SavedReply
from app.repositories.chat_repository import ChatRepository, RepositoryError
from app.repositories.memory_repository import MemoryRepository, memory_lock
from app.services import ollama_service
from app.services.document_service import (
    DOCUMENT_EXTENSIONS,
    MAX_CANDIDATES,
    RETRIEVAL_VERSION,
    STOP_WORDS,
    DocumentChunk,
    answer_from_document,
    extraction_version,
    normalized_words,
    process_document,
)
from app.services.scoped_scores import answer_scoped_scores, score_scopes
from app.services.conversation_context import bounded_messages, interpret
from app.services.source_relevance import PROFILE


def prepare_document(filename: str, content: bytes) -> dict:
    extension = PurePosixPath(filename).suffix.lower()
    content_hash = sha256(content).hexdigest()
    document = process_document(filename, content)
    return {
        "processing_key": f"{extraction_version(extension)}:{extension}:{content_hash}",
        "content_sha256": content_hash,
        "extracted_text": document.text,
        "chunks_json": json.dumps([asdict(chunk) for chunk in document.chunks], ensure_ascii=False),
        "pages_json": json.dumps(document.pages, ensure_ascii=False) if document.pages is not None else None,
        "report_json": json.dumps(document.report, ensure_ascii=False) if document.report is not None else None,
    }


def extraction_warning(processed) -> str | None:
    if "review_reason" in processed.keys() and processed["review_reason"]:
        return processed["review_reason"]
    warnings = [f"Trang {page['page']} — {page['warning']}" for page in json.loads(processed["report_json"] or "[]")
                if page["warning"]]
    if processed["report_json"] is None and ":.pdf:" in processed["processing_key"]:
        return "PDF cũ chưa có kiểm tra theo trang. Hãy xử lý lại trong Memory."
    return "\n".join(warnings) or None


def store_document(repo: ChatRepository, filename: str, content: bytes, document_id: int | None = None,
                   *, reuse: bool = False, learn: bool = True, conversation_id: int | None = None) -> dict:
    extension = PurePosixPath(filename).suffix.lower()
    if extension not in DOCUMENT_EXTENSIONS:
        raise ValueError("Vui lòng chọn file .md, .pdf, .doc hoặc .docx.")
    content_hash = sha256(content).hexdigest()
    processing_key = f"{extraction_version(extension)}:{extension}:{content_hash}"
    if reuse and document_id is None:
        with repo.connect() as db:
            duplicate = repo.find_duplicate_document(db, content_hash, extension)
            if duplicate is not None:
                processing_key = duplicate["processing_key"]
    existing = repo.get_processed_document(processing_key)
    processed = dict(existing) if existing is not None else prepare_document(filename, content)
    memory = MemoryRepository(repo)
    with memory_lock:
        # Lấy đúng phiên bản đã được ghi, kể cả khi trùng với bản vừa xử lý lại.
        stored = repo.save_document(filename, extension, content, processed, document_id, reuse=reuse)
        processed = repo.get_processed_document(stored["processing_key"])
        warning = memory.document_review(stored["processing_key"]) or extraction_warning(processed)
        stored["review_reason"] = warning
        if learn:
            chunks = [DocumentChunk(**chunk) for chunk in json.loads(processed["chunks_json"])]
            item = document_memory_item(stored["filename"], stored["processing_key"], chunks, warning)
            stored["memory_id"] = memory.learn_upload(item, conversation_id)
    return stored


def document_memory_item(source: str, processing_key: str, chunks: list[DocumentChunk],
                         review_reason: str | None = None) -> dict:
    # Nhận diện tài liệu theo định dạng và hash byte, kể cả khi đổi phiên bản bộ đọc.
    identity = processing_key.split(":", 1)[1]
    return {
        "source": source,
        "kind": "document",
        "fingerprint": sha256(f"document:{identity}".encode()).hexdigest(),
        "processing_key": processing_key,
        "review_reason": review_reason,
        "chunks": [(chunk, " ".join(normalized_words(f"{source} {chunk.context} {chunk.text}"))) for chunk in chunks]
        if not review_reason else [],
    }


def answer_cache_key(question: str, processing_key: str, revision: int) -> str:
    # ID hội thoại và ID tài liệu nằm trong khóa chính của bảng cache.
    settings = {
        "question": question,
        "content": processing_key,
        "revision": revision,
        "model": ollama_service.OLLAMA_MODEL,
        "prompt": ollama_service.EVIDENCE_INSTRUCTIONS,
        "options": ollama_service.EVIDENCE_OPTIONS,
        "schema": EvidenceReply.model_json_schema(),
        "retrieval": RETRIEVAL_VERSION,
        "relevance_profile": PROFILE,
        "candidate_limit": MAX_CANDIDATES,
        "stop_words": sorted(STOP_WORDS),
    }
    if score_scopes(question):
        settings["scoped_score_response"] = 2
    return sha256(json.dumps(settings, sort_keys=True).encode("utf-8")).hexdigest()


def reply_in_conversation(repo: ChatRepository, ollama: ollama_service.OllamaService,
                          conversation_id: int, question: str, *,
                          answer_selected: Callable[[str, int, list[str]], DocumentChatResponse] | None = None,
                          semantic_stamp: str | None = None) -> SavedReply:
    snapshot = repo.get_chat_context(conversation_id)
    document_id = snapshot["document_id"]
    cache_key = None
    cached = None
    revision = None
    if document_id is None:
        history = bounded_messages(repo, conversation_id)
        reply = DocumentChatResponse(answer=ollama.generate_reply(question, history) if history else
                                     ollama.generate_reply(question))
    else:
        revision = MemoryRepository(repo).current_revision()
        intent = interpret(repo, ollama, conversation_id, question, revision)
        if intent.clarification:
            reply = DocumentChatResponse(answer=intent.clarification, clarification=intent.clarification)
            repo.save_exchange(snapshot, question, reply, None, memory_revision=revision)
            return SavedReply(answer=reply.answer, clarification=reply.clarification)
        processing_key = snapshot["processing_key"]
        if answer_selected is None or semantic_stamp is not None:
            signature = json.dumps([processing_key, semantic_stamp, revision, intent.requirements], ensure_ascii=False)
            cache_key = answer_cache_key(intent.question, signature, snapshot["revision"])
        processed = repo.get_processed_document(processing_key)
        if processed is None:
            raise RepositoryError("Tài liệu đã thay đổi. Hãy gửi lại câu hỏi.", 409)
        warning = extraction_warning(processed) or MemoryRepository(repo).document_review(processing_key)
        cached = repo.get_cached_answer(conversation_id, document_id, cache_key) if not warning and cache_key else None
        if warning:
            reply = DocumentChatResponse(answer=f"Tài liệu cần kiểm tra trước khi hỏi đáp. {warning}")
            cache_key = None
        elif cached is not None:
            reply = DocumentChatResponse.model_validate_json(cached)
        elif answer_selected is not None:
            reply = answer_selected(intent.question, document_id, intent.requirements)
            if reply.search_status != "hybrid":
                cache_key = None
        else:
            chunks = [DocumentChunk(**chunk) for chunk in json.loads(processed["chunks_json"])]
            scopes = score_scopes(intent.question)
            if scopes:
                reply = answer_scoped_scores(intent.question, scopes, [
                    {"source": snapshot["filename"], "heading": processed["extracted_text"][:1000],
                     "text": chunk.text, "page": chunk.page, "page_end": chunk.page_end} for chunk in chunks
                ])
            else:
                reply = answer_from_document(intent.question, snapshot["filename"], chunks, ollama)
        reply.interpreted_question = intent.question if intent.question != question else None
    repo.save_exchange(snapshot, question, reply, cache_key, memory_revision=revision)
    return SavedReply(answer=reply.answer, sources=reply.sources, cached=cached is not None,
                      search_status=reply.search_status, search_notice=reply.search_notice, evidence=reply.evidence,
                      interpreted_question=reply.interpreted_question)

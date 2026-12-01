import json
from dataclasses import asdict
from hashlib import sha256
from pathlib import PurePosixPath

from app.models.chat import DocumentChatResponse, EvidenceReply, SavedReply
from app.repositories.chat_repository import ChatRepository, RepositoryError
from app.repositories.memory_repository import MemoryRepository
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
    processing_key = f"{extraction_version(extension)}:{extension}:{sha256(content).hexdigest()}"
    # Cùng byte, định dạng và phiên bản bộ đọc thì có thể dùng chung nội dung đã xử lý.
    existing = repo.get_processed_document(processing_key)
    processed = dict(existing) if existing is not None else prepare_document(filename, content)
    warning = extraction_warning(processed) or (MemoryRepository(repo).document_review(processing_key) if existing else None)
    stored = repo.save_document(filename, extension, content, processed, document_id, reuse=reuse, needs_review=bool(warning))
    stored["review_reason"] = warning
    if learn:
        chunks = [DocumentChunk(**chunk) for chunk in json.loads(processed["chunks_json"])]
        item = document_memory_item(stored["filename"], stored["processing_key"], chunks, warning)
        stored["memory_id"] = MemoryRepository(repo).learn_upload(item, conversation_id)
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
        "candidate_limit": MAX_CANDIDATES,
        "stop_words": sorted(STOP_WORDS),
    }
    return sha256(json.dumps(settings, sort_keys=True).encode("utf-8")).hexdigest()


def reply_in_conversation(repo: ChatRepository, ollama: ollama_service.OllamaService,
                          conversation_id: int, question: str) -> SavedReply:
    snapshot = repo.get_chat_context(conversation_id)
    document_id = snapshot["document_id"]
    cache_key = None
    cached = None
    if document_id is None:
        reply = DocumentChatResponse(answer=ollama.generate_reply(question))
    else:
        processing_key = snapshot["processing_key"]
        cache_key = answer_cache_key(question, processing_key, snapshot["revision"])
        processed = repo.get_processed_document(processing_key)
        if processed is None:
            raise RepositoryError("Tài liệu đã thay đổi. Hãy gửi lại câu hỏi.", 409)
        warning = extraction_warning(processed) or MemoryRepository(repo).document_review(processing_key)
        cached = repo.get_cached_answer(conversation_id, document_id, cache_key) if not warning else None
        if warning:
            reply = DocumentChatResponse(answer=f"Tài liệu cần kiểm tra trước khi hỏi đáp. {warning}")
            cache_key = None
        elif cached is not None:
            reply = DocumentChatResponse.model_validate_json(cached)
        else:
            chunks = [DocumentChunk(**chunk) for chunk in json.loads(processed["chunks_json"])]
            scopes = score_scopes(question)
            if scopes:
                reply = answer_scoped_scores(question, scopes, [
                    {"source": snapshot["filename"], "heading": processed["extracted_text"][:1000],
                     "text": chunk.text, "page": chunk.page} for chunk in chunks
                ])
            else:
                reply = answer_from_document(question, snapshot["filename"], chunks, ollama)
    repo.save_exchange(snapshot, question, reply, cache_key)
    return SavedReply(answer=reply.answer, sources=reply.sources, cached=cached is not None)

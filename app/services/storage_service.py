import json
import logging
import os
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict
from hashlib import sha256
from pathlib import PurePosixPath
from uuid import uuid4

from app.models.chat import DocumentChatResponse, EvidenceReply, SavedReply
from app.repositories.chat_repository import ChatRepository, RepositoryError
from app.repositories.memory_repository import MemoryRepository
from app.repositories.chroma_repository import VectorStoreError
from app.repositories.semantic_repository import CHUNKS, embedding_input, input_hash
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

logger = logging.getLogger(__name__)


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


def blocking_extraction_warning(processed) -> str | None:
    warning = extraction_warning(processed)
    explicit_review = "review_reason" in processed.keys() and processed["review_reason"]
    if (warning and not explicit_review and processed["report_json"] is not None
            and processed["processing_key"].startswith(("extraction-7:.pdf:", f"{extraction_version('.pdf')}:.pdf:"))
            and json.loads(processed["chunks_json"])):
        return None
    return warning


def _stored_document(db, document, status: str) -> dict:
    memory = db.execute("SELECT id, review_reason FROM memory_items WHERE processing_key=?",
                        (document["processing_key"],)).fetchone()
    processed = db.execute("""SELECT processing_key, report_json, review_reason, chunks_json FROM document_texts
                           WHERE processing_key=?""",
                           (document["processing_key"],)).fetchone()
    return dict(document, memory_id=memory["id"] if memory else None,
                review_reason=(memory["review_reason"] if memory else None) or blocking_extraction_warning(processed),
                extraction_warning=extraction_warning(processed), operation=status)


def _stage_vectors(semantic, item: dict) -> tuple[str, dict]:
    if semantic is None:
        raise RepositoryError("Semantic indexing is required for replacement.", 503)
    version = semantic.embedding.version()
    inputs = {}
    for chunk, _ in item["chunks"]:
        row = {"source": item["source"], "context": chunk.context, "text": chunk.text}
        inputs[input_hash(row)] = embedding_input(row)
    vectors = {}
    hashes = list(inputs)
    for offset in range(0, len(hashes), 16):
        batch = hashes[offset:offset + 16]
        vectors.update(zip(batch, semantic.embedding.embed([inputs[key] for key in batch], timeout=45), strict=True))
    if semantic.embedding.version() != version:
        raise RepositoryError("Embedding model changed during replacement. Please retry.", 409)
    return version, vectors


def store_document(repo: ChatRepository, filename: str, content: bytes, document_id: int | None = None,
                   *, reuse: bool = False, learn: bool = True, conversation_id: int | None = None,
                   independent: bool = False, semantic=None, expected_revision: int | None = None) -> dict:
    extension = PurePosixPath(filename).suffix.lower()
    if extension not in DOCUMENT_EXTENSIONS:
        raise ValueError("Vui lòng chọn file .md, .pdf, .doc hoặc .docx.")
    content_hash = sha256(content).hexdigest()
    processing_key = f"{extraction_version(extension)}:{extension}:{content_hash}"
    with repo.connect() as db:
        old = repo.require_document(db, document_id) if document_id is not None else None
        duplicate = repo.find_duplicate_document(db, content_hash)
        if old is not None:
            if expected_revision is not None and old["revision"] != expected_revision:
                raise RepositoryError("Document changed. Refresh before replacing it.", 409)
            if db.execute("SELECT content_sha256 FROM document_texts WHERE processing_key=?",
                          (old["processing_key"],)).fetchone()[0] == content_hash:
                return _stored_document(db, old, "unchanged")
        elif reuse:
            if duplicate is not None:
                return _stored_document(db, duplicate, "duplicate")
            repo.check_document_name(db, filename, independent)
        if duplicate and old is not None and PurePosixPath(duplicate["storage_name"]).suffix == extension:
            processing_key = duplicate["processing_key"]
        existing = db.execute("SELECT * FROM document_texts WHERE processing_key=?", (processing_key,)).fetchone()
        known_memory = db.execute("SELECT source FROM memory_items WHERE processing_key=?", (processing_key,)).fetchone()
    processed = dict(existing) if existing is not None else prepare_document(filename, content)
    warning = blocking_extraction_warning(processed)
    chunks = [DocumentChunk(**chunk) for chunk in json.loads(processed["chunks_json"])]
    item = document_memory_item(known_memory["source"] if known_memory else filename,
                                processed["processing_key"], chunks, warning)
    if old is not None:
        replacement_warning = extraction_warning(processed)
        if replacement_warning or not chunks:
            raise ValueError(replacement_warning or "The replacement contains no usable content.")
    memory = MemoryRepository(repo)
    storage_name = f"{uuid4().hex}{extension}"
    path = repo.uploads / storage_name
    published_file = False
    try:
        version, vectors = _stage_vectors(semantic, item) if old is not None else (None, {})
        vector_store = semantic.repository.vectors if version else None
        with (vector_store.lock if vector_store else nullcontext()):
            if vector_store:
                vector_store.prepare(version)
                vector_store.upsert(version, vectors)
                if set(vectors) != vector_store.existing(version, set(vectors)):
                    raise VectorStoreError("Could not verify replacement vectors.")
            with repo.connect(write=True) as db:
                if old is not None:
                    current = repo.require_document(db, document_id)
                    if (current["revision"], current["processing_key"]) != (old["revision"], old["processing_key"]):
                        raise RepositoryError("Document changed while preparing the replacement.", 409)
                elif reuse:
                    duplicate = repo.find_duplicate_document(db, content_hash)
                    if duplicate is not None:
                        return _stored_document(db, duplicate, "duplicate")
                    repo.check_document_name(db, filename, independent)
                repo.save_processed_document(db, processed)
                with path.open("xb") as stream:
                    published_file = True
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                if old is None:
                    document_id = db.execute("""INSERT INTO documents(filename,storage_name,byte_size,processing_key)
                        VALUES (?,?,?,?)""", (filename, storage_name, len(content), item["processing_key"])).lastrowid
                else:
                    db.execute("""UPDATE documents SET filename=?,storage_name=?,byte_size=?,processing_key=?,
                        revision=revision+1 WHERE id=?""",
                               (filename, storage_name, len(content), item["processing_key"], document_id))
                if learn or old is not None:
                    memory.learn_items(db, conversation_id, [item])
                stored = _stored_document(db, repo.require_document(db, document_id),
                                          "replaced" if old is not None else "created")
                if vector_store:
                    from app.services.document_analysis import reuse_sections
                    reuse_sections(db, old["processing_key"], item["processing_key"], processed["chunks_json"])
                    rows = [dict(row) for row in db.execute(f"{CHUNKS} WHERE i.id=?", (stored["memory_id"],))]
                    if not rows or {input_hash(row) for row in rows} != set(vectors) or stored["review_reason"]:
                        raise RepositoryError("Replacement evidence changed during staging. Please retry.", 409)
                    semantic.repository.commit_links(db, version, rows)
                    repo.retire_document(db, old)
    except BaseException:
        if published_file:
            try:
                repo.cleanup_uploads()
            except (OSError, sqlite3.DatabaseError):
                logger.warning("Upload cleanup deferred after interrupted document write")
        if old is not None and semantic is not None:
            semantic.needs_reconcile.set()
        raise
    if old is not None:
        repo.remove_upload(repo.uploads / old["storage_name"])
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
        "answer_verification": "current-code-conflicts-v1",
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
        warning = blocking_extraction_warning(processed) or MemoryRepository(repo).document_review(processing_key)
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
        if not warning and answer_selected is None and cached is None and (notice := extraction_warning(processed)):
            reply.search_notice = "\n".join(filter(None, (reply.search_notice, notice)))
    repo.save_exchange(snapshot, question, reply, cache_key, memory_revision=revision)
    return SavedReply(answer=reply.answer, blocks=reply.blocks, sources=reply.sources, cached=cached is not None,
                      search_status=reply.search_status, search_notice=reply.search_notice, evidence=reply.evidence,
                      interpreted_question=reply.interpreted_question)

"""Upgrade table-bearing documents off the request path, one identity per transaction."""
import json
import logging
from hashlib import sha256
from threading import Thread

from app.repositories.memory_repository import MemoryRepository, memory_lock
from app.services.document_service import EXTRACTION_VERSION, MAX_UPLOAD_BYTES, DocumentChunk
from app.services.storage_service import prepare_document, document_memory_item, extraction_warning

log = logging.getLogger(__name__)


def upgrade(repo, old, stop):
    key = old["processing_key"]
    path = repo.upload_path(old["storage_name"])
    with path.open("rb") as stream:
        raw = stream.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES or sha256(raw).hexdigest() != old["content_sha256"]:
        raise ValueError("File size or digest changed")
    processed = prepare_document(path.name, raw)
    if extraction_warning(processed):
        raise ValueError("Extraction requires review")
    chunks = [DocumentChunk(**c) for c in json.loads(processed["chunks_json"])]
    new_key = processed["processing_key"]
    if not chunks or new_key == key or stop.is_set():
        return
    with memory_lock, repo.connect(write=True) as db:
        if not db.execute("""SELECT 1 FROM documents WHERE id=? AND revision=? AND processing_key=?""",
                          (old["id"], old["revision"], key)).fetchone():
            return
        if not any(c.table_row for c in chunks):
            db.execute("INSERT OR IGNORE INTO table_scans VALUES (?,?)", (key, EXTRACTION_VERSION))
            return
        memory = db.execute("SELECT * FROM memory_items WHERE processing_key=?", (key,)).fetchone()
        if memory and memory["review_reason"]:
            return
        repo.save_processed_document(db, processed)
        MemoryRepository.invalidate_legacy_cache(db, key)
        for cache in ("grounded_cache", "semantic_answer_cache"):
            db.execute(f"""DELETE FROM {cache} WHERE EXISTS (
                SELECT 1 FROM json_each(response_json,'$.sources') s
                WHERE json_extract(s.value,'$.processing_key')=?
                OR json_extract(s.value,'$.document_id') IN
                   (SELECT id FROM documents WHERE processing_key=?))""", (key, key))
        db.execute("UPDATE documents SET processing_key=?,revision=revision+1 WHERE processing_key=?", (new_key, key))
        if memory:
            item = document_memory_item(memory["source"], new_key, chunks)
            if memory["fingerprint"] != item["fingerprint"]:
                raise ValueError("Memory identity changed")
            db.execute("DELETE FROM memory_labels WHERE memory_id=?", (memory["id"],))
            MemoryRepository(repo).learn_items(db, None, [item], refresh=True, invalidate_all=False)
        repo.delete_unused_text(db, key)


def migrate(repo, stop):
    with repo.connect() as db:
        queue = db.execute("""SELECT d.*,t.content_sha256 FROM documents d
            JOIN document_texts t USING(processing_key)
            WHERE d.processing_key NOT LIKE ? AND t.review_reason IS NULL
            AND NOT EXISTS (SELECT 1 FROM table_scans s WHERE s.processing_key=d.processing_key AND s.version=?)
            AND (lower(d.storage_name) LIKE '%.docx' OR lower(d.storage_name) LIKE '%.md'
                 OR lower(d.storage_name) LIKE '%.pdf') ORDER BY d.id""",
                           (EXTRACTION_VERSION + ":%", EXTRACTION_VERSION)).fetchall()
    for document in queue:
        if stop.is_set():
            break
        try:
            upgrade(repo, document, stop)
        except Exception as error:
            log.warning("Table migration skipped document %s, keeping stored data: %s", document["id"], error)


def start_migration(repo, stop):
    worker = Thread(target=migrate, args=(repo, stop), name="table-migration", daemon=True)
    worker.start()
    return worker

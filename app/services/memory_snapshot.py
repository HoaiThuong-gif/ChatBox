import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
from time import time

from app.repositories.chat_repository import ChatRepository, RepositoryError
from app.repositories.memory_repository import MemoryRepository
from app.services.document_service import EXTRACTION_VERSION
from app.services.developer_debug import TTL_SECONDS, prune

logger = logging.getLogger(__name__)
SNAPSHOT_FILE = re.compile(r"memory-(\d+)-v(\d+)\.json")
RETRY_DELAYS = (5, 20, 60, 300, 900)


class MemorySnapshots:
    def __init__(self, repo: ChatRepository) -> None:
        self.repo = repo
        self.memory = MemoryRepository(repo)
        self.directory = getattr(repo, "private_directory", repo.database.parent) / "memory-snapshots"
        self.stop = Event()
        self.wake = Event()
        self.export_lock = Lock()
        self.next_debug_cleanup = 0.0

    def path(self, memory_id: int, revision: int) -> Path:
        return self.directory / f"memory-{memory_id}-v{revision}.json"

    def status(self, item: dict) -> dict:
        revision = item.get("snapshot_revision")
        path = self.path(item["id"], revision)
        if item.get("snapshot_error"):
            state = "error"
        elif revision is not None and revision == item.get("exported_revision") and path.is_file():
            state = "ready"
        else:
            state = "pending"
        return dict(item, snapshot_status=state, snapshot_path=path.name if state == "ready" else None)

    @staticmethod
    def embedding(model_version: str | None, digest: str | None) -> dict | None:
        if not model_version or not digest:
            return None
        _, _, identity = model_version.partition(":")
        model, _, _ = identity.rpartition(":")
        return {
            "model": model or None, "model_version": model_version,
            "dimensions": 1024 if model.split(":")[0] == "bge-m3" else None,
            "vector_id": digest, "input_sha256": digest,
        }

    def detail(self, item: dict) -> dict:
        key = item["processing_key"]
        version, extension, _ = key.split(":", 2) if key and key.count(":") >= 2 else (None, None, None)
        method = None
        if item["pages"] and extension == ".pdf":
            method = "pdf_per_page"
        elif version in {"extraction-6", "extraction-7", EXTRACTION_VERSION}:
            method = {".md": "utf8", ".docx": "python-docx", ".doc": "libreoffice+python-docx"}.get(extension)
        originals = [{**{key: value for key, value in doc.items() if key != "storage_name"},
                      "url": f"/api/attachments/{doc['id']}"} for doc in item["documents"]]
        chunks = []
        for order, chunk in enumerate(item["chunks"], 1):
            fields = {key: value for key, value in chunk.items() if key not in {"model_version", "input_hash"}}
            chunks.append(dict(fields, order=order, original_url=originals[0]["url"] if originals else None,
                               embedding=self.embedding(chunk["model_version"], chunk["input_hash"])))
        return dict(item, documents=originals, chunks=chunks, extraction_method=method,
                    extraction_version=version, format=extension, storage={
                        "sqlite": "SQLite", "chroma": "ChromaDB", "snapshots": "JSON",
                    })

    def payload(self, item: dict) -> dict:
        detail = self.detail(item)
        indexed = sum(chunk["embedding"] is not None for chunk in detail["chunks"])
        content_status = item["status"]
        labels = item["metadata"]
        if item["kind"] != "document":
            classification = "not_applicable"
        elif content_status == "needs_review":
            classification = "needs_review"
        elif labels is None:
            classification = "pending"
        elif labels.get("taxonomy_version"):
            classification = labels.get("classification_status", "undetermined")
        else:
            classification = "classified" if any(labels.values()) else "undetermined"
        return {
            "schema_version": 1, "snapshot_revision": item["snapshot_revision"],
            "memory_id": item["id"], "kind": item["kind"], "source": item["source"], "learned_at_utc": item["created_at"],
            "document": {
                "id": item["document_id"], "originals": detail["documents"], "format": detail["format"],
                "sha256": item["content_sha256"], "processing_key": item["processing_key"],
            } if item["kind"] == "document" else None,
            "content": {
                "status": content_status, "extraction_method": detail["extraction_method"],
                "extraction_version": detail["extraction_version"], "review_reason": item["review_reason"],
                "pages": item["pages"], "review_pages": item["review_pages"],
                "extracted_text": item["extracted_text"], "chunks": detail["chunks"],
            },
            "classification": {"status": classification, "labels": labels},
            "embedding": {
                "store": "chroma", "linked_chunks": indexed, "total_chunks": len(detail["chunks"]),
                "index_status": "needs_review" if content_status == "needs_review" else
                                "linked" if indexed and indexed == len(detail["chunks"]) else
                                "partial" if indexed else "pending",
            },
            "storage": detail["storage"],
        }

    def export(self, memory_id: int) -> dict:
        with self.export_lock:
            return self._export(memory_id)

    def _export(self, memory_id: int) -> dict:
        item = self.memory.get_item(memory_id)
        status = self.status(item)
        if status["snapshot_status"] == "ready":
            return status
        revision = item["snapshot_revision"]
        temporary = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory, suffix=".tmp",
                                    delete=False) as output:
                temporary = Path(output.name)
                json.dump(self.payload(item), output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            with self.repo.connect(write=True) as db:
                changed = db.execute("""UPDATE memory_exports SET exported_revision = revision, error = NULL
                    WHERE memory_id = ? AND revision = ?""", (memory_id, revision)).rowcount
                if changed:
                    os.replace(temporary, self.path(memory_id, revision))
                    db.execute("DELETE FROM memory_export_retries WHERE memory_id=?", (memory_id,))
        except OSError as error:
            logger.exception("Could not export Memory %s", memory_id)
            with self.repo.connect(write=True) as db:
                changed = db.execute("""UPDATE memory_exports SET error = ?
                    WHERE memory_id = ? AND revision = ?""",
                    ("Không ghi được JSON snapshot. Có thể thử xuất lại.", memory_id, revision))
                if changed.rowcount:
                    attempts = (item["snapshot_attempts"] or 0) + 1
                    delay = RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1]
                    db.execute("""INSERT INTO memory_export_retries VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(memory_id) DO UPDATE SET revision=excluded.revision, attempts=excluded.attempts,
                        retry_at=excluded.retry_at, reason=excluded.reason""",
                        (memory_id, revision, attempts, time() + delay, type(error).__name__))
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove temporary snapshot %s", temporary)
        return self.status(self.memory.get_item(memory_id))

    def read(self, memory_id: int) -> tuple[bytes, str]:
        with self.repo.connect() as db:
            row = db.execute("""SELECT memory_id AS id, revision AS snapshot_revision, exported_revision,
                error AS snapshot_error FROM memory_exports WHERE memory_id = ?""", (memory_id,)).fetchone()
            if row is None:
                raise RepositoryError("Không tìm thấy mục Memory.")
            status = self.status(dict(row))
            if status["snapshot_status"] != "ready":
                raise RepositoryError("JSON snapshot chưa đồng bộ.", 409)
            path = self.path(memory_id, row["snapshot_revision"])
            if path.is_symlink():
                raise RepositoryError("Không tìm thấy JSON snapshot.")
            try:
                return path.read_bytes(), path.name
            except OSError as error:
                raise RepositoryError("Không đọc được JSON snapshot.", 503) from error

    def sync(self) -> None:
        self.repo.cleanup_uploads()
        if hasattr(self.repo, "user_id") and time() >= self.next_debug_cleanup:
            self.next_debug_cleanup = time() + 60
            with self.repo.connect() as db:
                expired = db.execute("""SELECT 1 FROM developer_turns WHERE created_at <= unixepoch()-?
                    UNION ALL SELECT 1 FROM developer_exact_metadata WHERE created_at <= unixepoch()-? LIMIT 1""",
                                     (TTL_SECONDS, TTL_SECONDS)).fetchone()
            if expired:
                with self.repo.connect(write=True) as db:
                    prune(db)
        with self.repo.connect() as db:
            states = {row["id"]: dict(row) for row in db.execute("""SELECT e.memory_id AS id,
                e.revision AS snapshot_revision, e.exported_revision, e.error AS snapshot_error,
                x.retry_at AS snapshot_retry_at FROM memory_exports e
                LEFT JOIN memory_export_retries x ON x.memory_id=e.memory_id AND x.revision=e.revision""")}
        for path in self.directory.glob("memory-*-v*.json"):
            match = SNAPSHOT_FILE.fullmatch(path.name)
            if match:
                memory_id, revision = map(int, match.groups())
                state = states.get(memory_id)
                if state is None or revision < state["snapshot_revision"]:
                    # A newer Memory can be published after the scan. Check SQLite again.
                    with self.repo.connect(write=True) as db:
                        current = db.execute("SELECT revision FROM memory_exports WHERE memory_id = ?",
                                             (memory_id,)).fetchone()
                        if current is None or revision < current["revision"]:
                            try:
                                path.unlink(missing_ok=True)
                            except OSError:
                                logger.warning("Could not remove obsolete snapshot %s", path)
        for memory_id, item in states.items():
            if self.stop.is_set():
                break
            status = self.status(item)["snapshot_status"]
            if status == "pending" or (status == "error" and (item["snapshot_retry_at"] or 0) <= time()):
                try:
                    self.export(memory_id)
                except RepositoryError as error:
                    if error.status_code != 404:
                        raise

    def run(self) -> None:
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self.sync()
            except (OSError, sqlite3.DatabaseError):
                logger.exception("Could not synchronize Memory snapshots")
            self.wake.wait(3)

    def start(self) -> Thread:
        thread = Thread(target=self.run, name="chatbox-snapshots", daemon=True)
        thread.start()
        return thread

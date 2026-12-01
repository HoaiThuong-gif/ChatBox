import json
from threading import RLock

from app.models.chat import DocumentChatResponse, DocumentRead
from app.repositories.chat_repository import ChatRepository, RepositoryError

memory_lock = RLock()
# Tài liệu dùng chung văn bản với thư viện. Ghi chú vẫn có nội dung riêng.
CHUNK_TEXT = """CASE WHEN i.processing_key IS NULL THEN c.text
    ELSE json_extract(d.chunks_json, '$[' || c.chunk_position || '].text') END"""


def fts_terms(words, operator: str) -> str:
    # Chỉ nhận token chữ/số đã chuẩn hóa, nên nội dung người dùng không trở thành cú pháp FTS.
    return f" {operator} ".join(f'"{word}"' for word in sorted(set(words))[:32] if word.isalnum())


class MemoryRepository:
    def __init__(self, chat: ChatRepository) -> None:
        self.chat = chat

    def list_items(self, words: list[str]) -> list[dict]:
        query = fts_terms(words, "AND")
        with self.chat.connect() as db:
            where = ""
            params = ()
            if query:
                where = """WHERE i.id IN (
                    SELECT c.memory_id FROM memory_index JOIN memory_chunks c ON c.id = memory_index.rowid
                    WHERE memory_index MATCH ?
                ) OR instr(replace(replace(lower(i.source), '_', ' '), '-', ' '), lower(?)) > 0"""
                params = (query, " ".join(words))
            rows = db.execute(
                f"""SELECT i.id, i.kind, i.source, i.created_at, i.review_reason, count(c.id) AS chunk_count
                    FROM memory_items i LEFT JOIN memory_chunks c ON c.memory_id = i.id
                    {where} GROUP BY i.id ORDER BY i.id DESC""", params,
            )
            return [dict(row, status="needs_review" if row["review_reason"] else "learned") for row in rows]

    def get_item(self, memory_id: int) -> dict:
        with self.chat.connect() as db:
            row = db.execute(
                """SELECT i.id, i.kind, i.source, i.created_at, i.review_reason, d.extracted_text, d.report_json,
                          i.processing_key IS NOT NULL AS can_reprocess
                   FROM memory_items i LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                   WHERE i.id = ?""", (memory_id,),
            ).fetchone()
            if row is None:
                raise RepositoryError("Không tìm thấy mục Memory.")
            chunks = db.execute(
                f"""SELECT {CHUNK_TEXT} AS text, c.page FROM memory_chunks c
                    JOIN memory_items i ON i.id = c.memory_id
                    LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                    WHERE c.memory_id = ? ORDER BY c.id""", (memory_id,),
            )
            item = dict(row, status="needs_review" if row["review_reason"] else "learned")
            item["pages"] = json.loads(item.pop("report_json") or "[]")
            item["chunks"] = [dict(chunk) for chunk in chunks]
            return item

    def recall(self, terms: set[str]) -> tuple[int, list[dict]]:
        query = fts_terms(terms, "OR")
        with self.chat.connect() as db:
            version = self.revision(db)
            if not query:
                return version, []
            # Giới hạn số đoạn theo từng mục để một tài liệu dài không che mất các nguồn khác.
            rows = db.execute(
                f"""WITH matches AS MATERIALIZED (
                       SELECT rowid AS chunk_id, rank AS score FROM memory_index WHERE memory_index MATCH ?
                   ), ranked AS (
                       SELECT m.chunk_id, m.score, ROW_NUMBER() OVER (
                           PARTITION BY c.memory_id ORDER BY m.score, m.chunk_id
                       ) AS position
                       FROM matches m JOIN memory_chunks c ON c.id = m.chunk_id
                   )
                   SELECT i.id AS memory_id, i.source, {CHUNK_TEXT} AS text, c.page, c.context,
                          substr(d.extracted_text, 1, 1000) AS heading, r.score AS bm25
                   FROM ranked r JOIN memory_chunks c ON c.id = r.chunk_id
                   JOIN memory_items i ON i.id = c.memory_id
                   LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                   WHERE r.position <= 6 AND i.review_reason IS NULL ORDER BY r.score, r.chunk_id""", (query,),
            )
            return version, [dict(row) for row in rows]

    def cached(self, conversation_id: int, cache_key: str | None) -> str | None:
        if cache_key is None:
            return None
        with self.chat.connect() as db:
            row = db.execute("SELECT response_json FROM grounded_cache WHERE conversation_id = ? AND cache_key = ?",
                             (conversation_id, cache_key)).fetchone()
            return row[0] if row else None

    def verify_revision(self, expected: int | None) -> None:
        if expected is not None:
            with self.chat.connect() as db:
                self.check_revision(db, expected)

    def current_revision(self) -> int:
        with self.chat.connect() as db:
            return self.revision(db)

    def document_review(self, processing_key: str) -> str | None:
        with self.chat.connect() as db:
            row = db.execute("""SELECT review_reason FROM memory_items
                WHERE substr(processing_key, instr(processing_key, ':') + 1) = ?""",
                (processing_key.split(":", 1)[1],)).fetchone()
            return row[0] if row else None

    def forget(self, memory_id: int | None = None) -> None:
        with memory_lock, self.chat.connect(write=True) as db:
            keys = [row[0] for row in db.execute(
                "SELECT processing_key FROM memory_items WHERE processing_key IS NOT NULL AND (? IS NULL OR id = ?)",
                (memory_id, memory_id),
            )]
            if memory_id is None:
                db.execute("DELETE FROM memory_items")
                db.execute("DELETE FROM memory_import_queue")
            elif not db.execute("DELETE FROM memory_items WHERE id = ?", (memory_id,)).rowcount:
                raise RepositoryError("Không tìm thấy mục Memory.")
            # Giữ lời thoại nhưng bỏ trích dẫn đã quên khỏi lịch sử hiển thị.
            condition = "json_extract(value, '$.memory_id') IS NOT NULL"
            params = ()
            if memory_id is not None:
                condition = "json_extract(value, '$.memory_id') = ?"
                params = (memory_id, memory_id)
            db.execute(
                f"""UPDATE messages SET sources_json = (
                       SELECT json_group_array(json(value)) FROM json_each(sources_json)
                       WHERE ( {condition} ) IS NOT TRUE
                    ) WHERE EXISTS (SELECT 1 FROM json_each(sources_json) WHERE {condition})""", params,
            )
            for key in keys:
                identity = key.split(":", 1)[1]
                db.execute(
                    """DELETE FROM memory_import_queue WHERE document_id IN (
                           SELECT id FROM documents WHERE substr(processing_key, instr(processing_key, ':') + 1) = ?
                       )""", (identity,),
                )
                db.execute(
                    """DELETE FROM answer_cache WHERE document_id IN (
                           SELECT id FROM documents WHERE substr(processing_key, instr(processing_key, ':') + 1) = ?
                       )""", (identity,),
                )
                db.execute(
                    """UPDATE conversations SET document_id = NULL WHERE document_id IN (
                           SELECT id FROM documents WHERE substr(processing_key, instr(processing_key, ':') + 1) = ?
                       )""", (identity,),
                )
                self.chat.delete_unused_text(db, key)
            self.invalidate(db)

    def pending_imports(self) -> list[int]:
        with self.chat.connect() as db:
            return [row[0] for row in db.execute("SELECT document_id FROM memory_import_queue ORDER BY document_id")]

    def finish_import(self, document_id: int, item: dict) -> None:
        with memory_lock, self.chat.connect(write=True) as db:
            pending = db.execute("DELETE FROM memory_import_queue WHERE document_id = ?", (document_id,))
            if pending.rowcount:
                self.learn_items(db, None, [item])

    def learn_upload(self, item: dict, conversation_id: int | None = None) -> int:
        with memory_lock, self.chat.connect(write=True) as db:
            self.learn_items(db, conversation_id, [item])
            row = db.execute("SELECT id FROM memory_items WHERE fingerprint = ?", (item["fingerprint"],)).fetchone()
            return row["id"]

    def save_turn(self, conversation_id: int, question: str, reply: DocumentChatResponse,
                  attachments: list[dict], expected_revision: int | None = None,
                  cache_key: str | None = None, learned: list[dict] | None = None,
                  read_documents: list[DocumentRead] | None = None) -> None:
        with self.chat.connect(write=True) as db:
            self.chat.require_conversation(db, conversation_id)
            self.check_revision(db, expected_revision)
            for attachment in attachments:
                current = self.chat.require_document(db, attachment["document_id"])
                if current["revision"] != attachment["revision"]:
                    raise RepositoryError("Tệp đã đổi trong lúc xử lý. Hãy gửi lại.", 409)
            if learned:
                warning = reply.answer
                items = list({item["fingerprint"]: item for item in learned}.values())
                trusted = [item for item in items if not item.get("review_reason")]
                added = self.learn_items(db, conversation_id, trusted)
                self.learn_items(db, conversation_id, [item for item in items if item.get("review_reason")])
                existing = len(trusted) - added
                reply.answer = (f"Đã học {added} mục vào Memory." if added else "")
                if existing:
                    reply.answer = f"{reply.answer} {existing} mục đã có trong Memory.".strip()
                if warning:
                    reply.answer = f"{reply.answer}\n{warning}".strip()
            user_id = db.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', ?)",
                (conversation_id, question),
            ).lastrowid
            db.executemany(
                """INSERT INTO message_attachments (message_id, position, document_id, filename, byte_size)
                   VALUES (?, ?, ?, ?, ?)""",
                [(user_id, index, item["document_id"], item["filename"], item["byte_size"])
                 for index, item in enumerate(attachments)],
            )
            # Lưu nội dung đã hiển thị để lịch sử vẫn giữ đúng văn bản khi tệp gốc thay đổi.
            db.execute(
                """INSERT INTO messages (conversation_id, role, content, sources_json, read_documents_json)
                   VALUES (?, 'assistant', ?, ?, ?)""",
                (conversation_id, reply.answer,
                 json.dumps([item.model_dump() for item in reply.sources], ensure_ascii=False),
                 json.dumps([item.model_dump() for item in read_documents or []], ensure_ascii=False)),
            )
            if cache_key and reply.sources:
                db.execute("INSERT OR IGNORE INTO grounded_cache VALUES (?, ?, ?)",
                           (conversation_id, cache_key, reply.model_dump_json()))

    def learn_items(self, db, conversation_id: int | None, items: list[dict], *, refresh: bool = False) -> int:
        added = 0
        changed = False
        for item in items:
            key = item.get("processing_key")
            reason = item.get("review_reason")
            existing = db.execute("SELECT id, processing_key, review_reason FROM memory_items WHERE fingerprint = ?",
                                  (item["fingerprint"],)).fetchone()
            if existing is not None:
                if key is None or (not refresh and existing["processing_key"] == key
                                   and existing["review_reason"] == reason):
                    continue
                memory_id = existing["id"]
                if reason and not refresh:
                    db.execute("UPDATE memory_items SET review_reason = ? WHERE id = ?", (reason, memory_id))
                    self.invalidate_legacy_cache(db, key)
                    self.bump_document_revisions(db, key)
                    changed = True
                    continue
                db.execute("UPDATE memory_items SET processing_key = ?, review_reason = ? WHERE id = ?",
                           (key, reason, memory_id))
                db.execute("DELETE FROM memory_chunks WHERE memory_id = ?", (memory_id,))
                if existing["processing_key"] is not None:
                    self.chat.delete_unused_text(db, existing["processing_key"])
            else:
                memory_id = db.execute(
                    """INSERT INTO memory_items (fingerprint, kind, source, conversation_id, processing_key, review_reason)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (item["fingerprint"], item["kind"], item["source"], conversation_id, key, reason),
                ).lastrowid
                added += 1
            db.executemany(
                """INSERT INTO memory_chunks (memory_id, text, page, context, terms, chunk_position)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(memory_id, "" if key else chunk.text, chunk.page, chunk.context, terms,
                  position if key else None) for position, (chunk, terms) in enumerate(item["chunks"])],
            )
            changed = True
        if changed:
            self.invalidate(db)
        return added

    @staticmethod
    def invalidate_legacy_cache(db, processing_key: str) -> None:
        db.execute("""DELETE FROM answer_cache WHERE document_id IN (
            SELECT id FROM documents WHERE substr(processing_key, instr(processing_key, ':') + 1) = ?
        )""", (processing_key.split(":", 1)[1],))

    @staticmethod
    def bump_document_revisions(db, processing_key: str) -> None:
        db.execute("""UPDATE documents SET revision = revision + 1
            WHERE substr(processing_key, instr(processing_key, ':') + 1) = ?""", (processing_key.split(":", 1)[1],))

    def reprocess_source(self, memory_id: int) -> dict:
        with self.chat.connect() as db:
            result = db.execute("""SELECT i.fingerprint, i.processing_key, i.source, t.content_sha256,
                    d.storage_name
                FROM memory_items i LEFT JOIN document_texts t ON t.processing_key = i.processing_key
                LEFT JOIN documents d ON substr(d.processing_key, instr(d.processing_key, ':') + 1)
                    = substr(i.processing_key, instr(i.processing_key, ':') + 1)
                WHERE i.id = ? ORDER BY d.id LIMIT 1""", (memory_id,)).fetchone()
            if result is None:
                raise RepositoryError("Không tìm thấy mục Memory.")
            if result["processing_key"] is None:
                raise RepositoryError("Mục Memory này không liên kết với tệp gốc.", 400)
            return dict(result, revision=self.revision(db))

    def finish_reprocessing(self, memory_id: int, original: dict, processed: dict | None,
                            item: dict | None, warning: str | None) -> None:
        old_key = original["processing_key"]
        with memory_lock, self.chat.connect(write=True) as db:
            self.check_revision(db, original["revision"])
            if not db.execute("SELECT 1 FROM memory_items WHERE id = ? AND processing_key = ?",
                              (memory_id, old_key)).fetchone():
                raise RepositoryError("Mục Memory đã thay đổi. Hãy tải lại danh sách.", 409)
            self.invalidate_legacy_cache(db, old_key)
            if warning:
                # Giữ bản cũ để đối chiếu, nhưng loại khỏi đường truy xuất kiến thức.
                db.execute("UPDATE memory_items SET review_reason = ? WHERE id = ?", (warning, memory_id))
                self.bump_document_revisions(db, old_key)
                self.invalidate(db)
                return
            key = processed["processing_key"]
            self.chat.save_processed_document(db, processed, refresh=True)
            document_keys = [row[0] for row in db.execute("""SELECT DISTINCT processing_key FROM documents
                WHERE substr(processing_key, instr(processing_key, ':') + 1) = ?""", (old_key.split(":", 1)[1],))]
            db.execute("""UPDATE documents SET processing_key = ?, revision = revision + 1
                WHERE substr(processing_key, instr(processing_key, ':') + 1) = ?""", (key, old_key.split(":", 1)[1]))
            self.learn_items(db, None, [item], refresh=True)
            for unused in document_keys:
                self.chat.delete_unused_text(db, unused)

    @staticmethod
    def revision(db) -> int:
        return db.execute("SELECT revision FROM memory_state WHERE id = 1").fetchone()[0]

    def check_revision(self, db, expected: int | None) -> None:
        if expected is not None and self.revision(db) != expected:
            raise RepositoryError("Memory đã thay đổi trong lúc xử lý. Hãy gửi lại câu hỏi.", 409)

    @staticmethod
    def invalidate(db) -> None:
        # Phiên bản cũng ngăn một câu trả lời đang xử lý ghi lại cache sau khi xóa Memory.
        db.execute("UPDATE memory_state SET revision = revision + 1 WHERE id = 1")
        db.execute("DELETE FROM grounded_cache")

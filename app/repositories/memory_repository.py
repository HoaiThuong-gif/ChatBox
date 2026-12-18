import json
import sqlite3
from contextlib import nullcontext
from threading import RLock

from app.models.chat import DocumentChatResponse, DocumentRead
from app.repositories.chat_repository import ChatRepository, RepositoryError
from app.repositories.rule_repository import RuleRepository
from app.services.developer_debug import bounded, enabled as debug_enabled, evidence, message_saved

memory_lock = RLock()
KEYWORD_LIMIT_PER_MEMORY = 6
FTS_TERM_LIMIT = 32
# Tài liệu dùng chung văn bản với thư viện. Ghi chú vẫn có nội dung riêng.
CHUNK_TEXT = """CASE WHEN i.processing_key IS NULL THEN c.text
    ELSE json_extract(d.chunks_json, '$[' || c.chunk_position || '].text') END"""
CHUNK_JSON = "json_extract(d.chunks_json, '$[' || c.chunk_position || ']')"
CHUNK_PAGE_END = f"json_extract({CHUNK_JSON}, '$.page_end')"
ACTIVE_SOURCE = """(i.kind = 'note' OR EXISTS (
    SELECT 1 FROM documents active_doc WHERE active_doc.processing_key=i.processing_key
))"""


def fts_terms(words, operator: str) -> str:
    # Chỉ nhận token chữ/số đã chuẩn hóa, nên nội dung người dùng không trở thành cú pháp FTS.
    return f" {operator} ".join(f'"{word}"' for word in sorted(set(words))[:FTS_TERM_LIMIT] if word.isalnum())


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
                f"""SELECT i.id, i.kind, i.source, i.created_at, i.review_reason, count(c.id) AS chunk_count,
                           e.revision AS snapshot_revision, e.exported_revision, e.error AS snapshot_error,
                           x.attempts AS snapshot_attempts, x.retry_at AS snapshot_retry_at,
                           x.reason AS snapshot_error_type
                    FROM memory_items i LEFT JOIN memory_chunks c ON c.memory_id = i.id
                    JOIN memory_exports e ON e.memory_id = i.id
                    LEFT JOIN memory_export_retries x ON x.memory_id=e.memory_id AND x.revision=e.revision
                    {where} GROUP BY i.id ORDER BY i.id DESC""", params,
            )
            return [dict(row, status="needs_review" if row["review_reason"] else "learned") for row in rows]

    def get_item(self, memory_id: int, connection=None) -> dict:
        with (self.chat.connect() if connection is None else nullcontext(connection)) as db:
            row = db.execute(
                f"""SELECT i.id, i.kind, i.source, i.created_at, i.review_reason, d.extracted_text, d.report_json,
                          i.review_report_json, i.processing_key, d.content_sha256, m.metadata_json,
                          e.revision AS snapshot_revision, e.exported_revision, e.error AS snapshot_error,
                          x.attempts AS snapshot_attempts, x.retry_at AS snapshot_retry_at,
                          x.reason AS snapshot_error_type,
                          i.processing_key IS NOT NULL AND {ACTIVE_SOURCE} AS can_reprocess
                   FROM memory_items i LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                   LEFT JOIN memory_labels m ON m.memory_id = i.id
                   JOIN memory_exports e ON e.memory_id = i.id
                   LEFT JOIN memory_export_retries x ON x.memory_id=e.memory_id AND x.revision=e.revision
                   WHERE i.id = ?""", (memory_id,),
            ).fetchone()
            if row is None:
                raise RepositoryError("Không tìm thấy mục Memory.")
            chunks = db.execute(
                f"""SELECT c.id, {CHUNK_TEXT} AS text, c.page, c.context, c.chunk_position AS position,
                           {CHUNK_PAGE_END} AS page_end, json_extract({CHUNK_JSON}, '$.origins') AS origins,
                           l.model_version, l.input_hash
                    FROM memory_chunks c
                    JOIN memory_items i ON i.id = c.memory_id
                    LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                    LEFT JOIN embedding_links l ON l.chunk_id = c.id AND l.fingerprint = i.fingerprint
                         AND l.processing_key IS i.processing_key AND i.review_reason IS NULL AND d.review_reason IS NULL
                    WHERE c.memory_id = ? ORDER BY c.chunk_position, c.id""", (memory_id,),
            )
            item = dict(row, status="needs_review" if row["review_reason"] else "learned")
            item["documents"] = [dict(doc) for doc in db.execute(
                """SELECT id, filename, revision, storage_name, byte_size FROM documents
                   WHERE processing_key = ? ORDER BY id""",
                (row["processing_key"],),
            )]
            item["document_id"] = item["documents"][0]["id"] if item["documents"] else None
            item["metadata"] = json.loads(item.pop("metadata_json") or "null")
            item["pages"] = json.loads(item.pop("report_json") or "[]")
            item["review_pages"] = json.loads(item.pop("review_report_json") or "[]")
            item["chunks"] = [dict(chunk, origins=json.loads(chunk["origins"] or "[]")) for chunk in chunks]
            return item

    def recall(self, terms: set[str], processing_keys: set[str] | None = None) -> tuple[int, list[dict]]:
        query = fts_terms(terms, "OR")
        with self.chat.connect() as db:
            version = self.revision(db)
            if not query:
                return version, []
            # Giới hạn số đoạn theo từng mục để một tài liệu dài không che mất các nguồn khác.
            cte = """WITH matches AS MATERIALIZED (
                       SELECT rowid AS chunk_id, rank AS score FROM memory_index WHERE memory_index MATCH ?
                   ), ranked AS (
                       SELECT m.chunk_id, m.score, ROW_NUMBER() OVER (
                           PARTITION BY c.memory_id ORDER BY m.score, m.chunk_id
                       ) AS position
                       FROM matches m JOIN memory_chunks c ON c.id = m.chunk_id
                   )"""
            params = (query, None if processing_keys is None else 1, json.dumps(sorted(processing_keys or ())))
            rows = db.execute(
                f"""{cte}
                   SELECT c.id AS chunk_id, i.processing_key, i.id AS memory_id, i.source, {CHUNK_TEXT} AS text, c.page, c.context,
                          {CHUNK_PAGE_END} AS page_end,
                          substr(d.extracted_text, 1, 1000) AS heading, r.score AS bm25
                   FROM ranked r JOIN memory_chunks c ON c.id = r.chunk_id
                   JOIN memory_items i ON i.id = c.memory_id
                   LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                   WHERE r.position <= {KEYWORD_LIMIT_PER_MEMORY} AND i.review_reason IS NULL AND d.review_reason IS NULL AND {ACTIVE_SOURCE}
                   AND (? IS NULL OR i.processing_key IN (SELECT value FROM json_each(?)))
                   ORDER BY r.score, r.chunk_id""",
                params,
            ).fetchall()
            if debug_enabled():
                try:
                    inspected = db.execute(f"""{cte}, diagnostic AS (
                        SELECT r.chunk_id, i.id AS memory_id, i.source AS filename, i.processing_key, r.score AS bm25,
                               row_number() OVER (ORDER BY r.score, r.chunk_id) AS fts_match_rank,
                               CASE
                                   WHEN r.position > {KEYWORD_LIMIT_PER_MEMORY} THEN 'keyword_candidate_limit'
                                   WHEN i.review_reason IS NOT NULL OR d.review_reason IS NOT NULL THEN 'source_needs_review'
                                   WHEN NOT {ACTIVE_SOURCE} THEN 'inactive_source'
                                   WHEN ? IS NOT NULL AND (i.processing_key IS NULL OR
                                       i.processing_key NOT IN (SELECT value FROM json_each(?)))
                                       THEN 'source_scope'
                               END AS reason
                        FROM ranked r JOIN memory_chunks c ON c.id = r.chunk_id
                        JOIN memory_items i ON i.id = c.memory_id
                        LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                    ) SELECT * FROM diagnostic ORDER BY fts_match_rank LIMIT 81""", params)
                    evidence("keyword_match", query=query, term_limit=FTS_TERM_LIMIT,
                             candidates=[dict(row) for row in inspected])
                except sqlite3.DatabaseError:
                    evidence("keyword_match", status="NOT_AVAILABLE")
            return version, [dict(row) for row in rows]

    def vector_link(self, memory_id: int, chunk_id: int) -> tuple[str, str]:
        with self.chat.connect() as db:
            row = db.execute(f"""SELECT l.model_version, l.input_hash
                FROM memory_chunks c JOIN memory_items i ON i.id = c.memory_id
                LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                JOIN embedding_links l ON l.chunk_id = c.id AND l.fingerprint = i.fingerprint
                     AND l.processing_key IS i.processing_key
                WHERE i.id = ? AND c.id = ? AND i.review_reason IS NULL AND d.review_reason IS NULL AND {ACTIVE_SOURCE}""",
                (memory_id, chunk_id)).fetchone()
            if row is None:
                raise RepositoryError("Đoạn này chưa có liên kết vector còn hiệu lực.")
            return row["model_version"], row["input_hash"]

    def cached(self, conversation_id: int, cache_key: str | None) -> str | None:
        if cache_key is None:
            return None
        with self.chat.connect() as db:
            row = db.execute("SELECT response_json FROM grounded_cache WHERE conversation_id = ? AND cache_key = ?",
                             (conversation_id, cache_key)).fetchone()
            return row[0] if row else None

    def remember_exact(self, conversation_id: int, cache_key: str, reply: DocumentChatResponse,
                       revision: int, rule_revision: int, generation: int, *, debug_metadata=None) -> None:
        inserted = False
        with self.chat.connect(write=True) as db:
            self.check_revision(db,revision)
            RuleRepository.check_revision(db,rule_revision)
            if db.execute("SELECT generation FROM semantic_state WHERE id=1").fetchone()[0] == generation:
                inserted = bool(db.execute("INSERT OR IGNORE INTO grounded_cache VALUES (?,?,?)",
                                           (conversation_id,cache_key,reply.model_dump_json())).rowcount)
        if inserted and debug_metadata is not None:
            question, dependencies = debug_metadata
            try:
                with self.chat.connect(write=True) as db:
                    db.execute("""INSERT OR IGNORE INTO developer_exact_metadata
                        (conversation_id,cache_key,question,dependencies_json)
                        SELECT conversation_id,cache_key,?,? FROM grounded_cache
                        WHERE conversation_id=? AND cache_key=?""",
                               (bounded(question), json.dumps(bounded(dependencies)), conversation_id, cache_key))
            except sqlite3.DatabaseError:
                # Diagnostic storage must not roll back a valid cache entry.
                pass

    def current_revision(self) -> int:
        with self.chat.connect() as db:
            return self.revision(db)

    def document_review(self, processing_key: str) -> str | None:
        with self.chat.connect() as db:
            row = db.execute("SELECT review_reason FROM memory_items WHERE processing_key = ?",
                             (processing_key,)).fetchone()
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
            params = []
            if memory_id is not None:
                condition = "json_extract(value, '$.memory_id') = ?"
                params.append(memory_id)
            if keys:
                db.executemany("DELETE FROM document_analysis WHERE processing_key=?", [(key,) for key in keys])
                identity = "json_extract(value, '$.processing_key')"
                condition += f""" OR substr({identity}, instr({identity}, ':') + 1)
                                  IN (SELECT value FROM json_each(?))"""
                params.append(json.dumps([key.split(":", 1)[1] for key in keys]))
            affected = f"SELECT id FROM messages WHERE EXISTS (SELECT 1 FROM json_each(sources_json) WHERE {condition})"
            db.execute(f"""INSERT OR IGNORE INTO operational_messages SELECT id FROM messages
                WHERE id IN ({affected}) OR id IN (SELECT id-1 FROM ({affected}))""", params * 2)
            db.execute(
                f"""DELETE FROM message_evidence WHERE message_id IN (
                    SELECT id FROM messages
                    WHERE EXISTS (SELECT 1 FROM json_each(sources_json) WHERE {condition})
                )""", params,
            )
            db.execute(
                f"""UPDATE messages SET sources_json = (
                       SELECT json_group_array(json(value)) FROM json_each(sources_json)
                       WHERE ( {condition} ) IS NOT TRUE
                    ) WHERE EXISTS (SELECT 1 FROM json_each(sources_json) WHERE {condition})""", params * 2,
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
                  read_documents: list[DocumentRead] | None = None, *, context_mode: str | None = None,
                  rule_revision: int | None = None, search_generation: int | None = None,
                  operational: bool = False, output_gate=None,
                  checked_attachments: list[dict] | None = None, turn_context: dict | None = None) -> DocumentChatResponse:
        with self.chat.connect(write=True) as db:
            self.chat.require_conversation(db, conversation_id)
            self.check_revision(db, expected_revision)
            RuleRepository.check_revision(db, rule_revision)
            if search_generation is not None and db.execute(
                "SELECT generation FROM semantic_state WHERE id=1"
            ).fetchone()[0] != search_generation:
                raise RepositoryError("Chỉ mục vừa thay đổi. Hãy gửi lại câu hỏi.", 409)
            self.check_attachments(db, attachments if checked_attachments is None else checked_attachments)
            if learned:
                warning = reply.answer
                items = list({item["fingerprint"]: item for item in learned}.values())
                trusted = [item for item in items if not item.get("review_reason")]
                added = self.learn_items(db, conversation_id, trusted)
                self.learn_items(db, conversation_id, [item for item in items if item.get("review_reason")])
                existing = len(trusted) - added
                reply.answer = (f"Đã lưu {added} mục vào Memory." if added else "")
                if existing:
                    reply.answer = f"{reply.answer} {existing} mục đã có trong Memory.".strip()
                if warning:
                    reply.answer = f"{reply.answer}\n{warning}".strip()
                if output_gate:
                    reply = output_gate(reply)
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
            message_id = db.execute(
                """INSERT INTO messages (conversation_id, role, content, sources_json, read_documents_json)
                   VALUES (?, 'assistant', ?, ?, ?)""",
                (conversation_id, reply.answer,
                 json.dumps([item.model_dump() for item in reply.sources], ensure_ascii=False),
                 json.dumps([item.model_dump() for item in read_documents or []], ensure_ascii=False)),
            ).lastrowid
            self.chat.save_evidence(db, message_id, reply)
            if turn_context and "table_version" in turn_context and not operational:
                current = db.execute("SELECT message_id FROM conversation_tables WHERE conversation_id=?",
                                     (conversation_id,)).fetchone()
                if (current[0] if current else None) != turn_context["table_version"]:
                    raise RepositoryError("Bảng đã thay đổi. Hãy gửi lại yêu cầu.", 409)
                if session := turn_context.get("table_session"):
                    db.execute("INSERT OR REPLACE INTO conversation_tables VALUES (?,?,?)",
                               (conversation_id, message_id, json.dumps(session, ensure_ascii=False)))
                elif not reply.clarification:
                    db.execute("DELETE FROM conversation_tables WHERE conversation_id=?", (conversation_id,))
            if turn_context and not operational:
                db.execute("""INSERT INTO turn_context(message_id,user_message_id,intent_kind,action,
                    reference_id,scope_json,rule_revision) VALUES(?,?,?,?,?,?,?)""",
                    (message_id,user_id,turn_context["kind"],turn_context["action"],turn_context.get("reference_id"),
                     json.dumps(turn_context["scope"]),rule_revision))
            if reply.answer_origin in {"memory","mixed"} or reply.sources:
                db.execute("INSERT INTO message_delivery(message_id,answer_origin) VALUES (?,?)",
                           (user_id,reply.answer_origin or "memory"))
            if operational:
                db.executemany("INSERT INTO operational_messages VALUES (?)", [(user_id,), (message_id,)])
            if context_mode:
                self.chat.save_context(db, user_id, message_id, context_mode, reply, expected_revision)
            if cache_key and reply.sources:
                db.execute("INSERT OR IGNORE INTO grounded_cache VALUES (?, ?, ?)",
                           (conversation_id, cache_key, reply.model_dump_json()))
        message_saved(message_id)
        return reply

    def check_attachments(self, db, attachments: list[dict]) -> None:
        for attachment in attachments:
            current = self.chat.require_document(db, attachment["document_id"])
            if (current["revision"], current["processing_key"]) != (attachment["revision"], attachment["processing_key"]):
                raise RepositoryError("Tệp đã đổi trong lúc xử lý. Hãy gửi lại.", 409)

    def learn_items(self, db, conversation_id: int | None, items: list[dict], *, refresh: bool = False,
                    invalidate_all: bool = True) -> int:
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
                    changed = True
                    continue
                db.execute("""UPDATE memory_items SET processing_key = ?, review_reason = ?,
                              review_report_json = NULL WHERE id = ?""",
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
        if changed and invalidate_all:
            self.invalidate(db)
        return added

    @staticmethod
    def invalidate_legacy_cache(db, processing_key: str) -> None:
        db.execute("""DELETE FROM answer_cache WHERE document_id IN (
            SELECT id FROM documents WHERE substr(processing_key, instr(processing_key, ':') + 1) = ?
        )""", (processing_key.split(":", 1)[1],))

    def reprocess_source(self, memory_id: int) -> dict:
        with self.chat.connect() as db:
            records = list(db.execute("""SELECT i.fingerprint, i.processing_key, i.source, t.content_sha256,
                    d.storage_name, d.id AS document_id, d.revision AS document_revision
                FROM memory_items i LEFT JOIN document_texts t ON t.processing_key = i.processing_key
                LEFT JOIN documents d ON d.processing_key = i.processing_key
                WHERE i.id = ? ORDER BY d.id""", (memory_id,)))
            if not records:
                raise RepositoryError("Không tìm thấy mục Memory.")
            result = next((row for row in records if row["storage_name"]
                           and (self.chat.uploads / row["storage_name"]).is_file()), records[0])
            if result["processing_key"] is None:
                raise RepositoryError("Mục Memory này không liên kết với tệp gốc.", 400)
            if not result["document_id"]:
                raise RepositoryError("Không có tài liệu hiện hành để xử lý lại.", 409)
            revisions = [(row["document_id"], row["document_revision"]) for row in records
                         if row["document_id"] is not None]
            return dict(result, document_revisions=revisions)

    def finish_reprocessing(self, memory_id: int, original: dict, processed: dict | None,
                            item: dict | None, warning: str | None) -> None:
        old_key = original["processing_key"]
        with memory_lock, self.chat.connect(write=True) as db:
            documents = list(db.execute("""SELECT id, revision, processing_key FROM documents
                WHERE processing_key = ? ORDER BY id""", (old_key,)))
            revisions = [(row["id"], row["revision"]) for row in documents]
            if revisions != original["document_revisions"] or not db.execute(
                "SELECT 1 FROM memory_items WHERE id = ? AND processing_key = ? AND fingerprint = ?",
                (memory_id, old_key, original["fingerprint"]),
            ).fetchone():
                raise RepositoryError("Mục Memory đã thay đổi. Hãy tải lại danh sách.", 409)
            self.invalidate_legacy_cache(db, old_key)
            if warning:
                # Giữ bản cũ để đối chiếu, nhưng loại khỏi đường truy xuất kiến thức.
                db.execute("""UPDATE memory_items SET review_reason = ?, review_report_json = ? WHERE id = ?""",
                           (warning, processed["report_json"] if processed else None, memory_id))
                db.execute("UPDATE document_texts SET review_reason = ? WHERE processing_key = ?",
                           (warning, old_key))
                self.invalidate(db)
                return
            key = processed["processing_key"]
            self.chat.save_processed_document(db, processed, refresh=True)
            db.execute("DELETE FROM memory_labels WHERE memory_id = ?", (memory_id,))
            db.execute("UPDATE documents SET processing_key = ? WHERE processing_key = ?", (key, old_key))
            self.learn_items(db, None, [item], refresh=True)
            for unused in {row["processing_key"] for row in documents} - {key}:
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

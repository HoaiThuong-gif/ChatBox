import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from app.models.chat import DocumentChatResponse

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
DOCUMENT_COLUMNS = "id, filename, byte_size, revision, created_at"
GENERATED_FILENAME = re.compile(r"[a-f0-9]{32}\.(md|pdf|doc|docx)")
logger = logging.getLogger(__name__)


ANALYSIS_SCHEMA = """CREATE TABLE IF NOT EXISTS document_analysis (
    processing_key TEXT PRIMARY KEY REFERENCES document_texts(processing_key) ON DELETE CASCADE,
    version TEXT NOT NULL, state TEXT NOT NULL, total INTEGER NOT NULL, done INTEGER NOT NULL,
    payload TEXT NOT NULL, error TEXT
)"""


class RepositoryError(Exception):
    def __init__(self, message: str, status_code: int = 404, *, code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class ChatRepository:
    def __init__(self, database: Path, uploads: Path) -> None:
        self.database = database
        self.uploads = uploads

    def upload_path(self, storage_name: str) -> Path:
        path = self.uploads / storage_name
        if not GENERATED_FILENAME.fullmatch(storage_name) or path.resolve().parent != self.uploads.resolve():
            raise RepositoryError("Không tìm thấy tệp gốc.")
        return path

    @contextmanager
    def connect(self, *, write: bool = False):
        connection = sqlite3.connect(self.database, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.uploads.mkdir(parents=True, exist_ok=True)
        with self.connect(write=True) as db:
            # executescript tự kết thúc giao dịch đang mở, nên khai báo giao dịch cho DDL bên trong.
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_PATH.read_text(encoding="utf-8"))
            if db.execute("PRAGMA user_version").fetchone()[0] < 1:
                # Chỉ thêm bảng và chỉ mục. Các hội thoại, tài liệu và tin nhắn cũ giữ nguyên ID.
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_PATH.with_name("memory_schema.sql").read_text(encoding="utf-8"))
            if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                db.execute("ALTER TABLE document_texts ADD COLUMN pages_json TEXT")
                db.execute("ALTER TABLE messages ADD COLUMN read_documents_json TEXT NOT NULL DEFAULT '[]'")
                db.execute("PRAGMA user_version = 2")
            if db.execute("PRAGMA user_version").fetchone()[0] < 3:
                self.link_legacy_memory(db)
            if db.execute("PRAGMA user_version").fetchone()[0] < 4:
                # Lên lịch nhập kho cũ một lần, không suy ra từ danh sách file ở mỗi lần mở app.
                db.execute("""CREATE TABLE memory_import_queue (
                    document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE
                )""")
                db.execute("""INSERT INTO memory_import_queue
                    SELECT d.id FROM documents d WHERE NOT EXISTS (
                        SELECT 1 FROM memory_items m
                        WHERE substr(m.processing_key, instr(m.processing_key, ':') + 1)
                            = substr(d.processing_key, instr(d.processing_key, ':') + 1)
                    )""")
                db.execute("PRAGMA user_version = 4")
            if db.execute("PRAGMA user_version").fetchone()[0] < 5:
                db.execute("ALTER TABLE document_texts ADD COLUMN report_json TEXT")
                db.execute("ALTER TABLE memory_items ADD COLUMN review_reason TEXT")
                db.execute("""UPDATE memory_items SET review_reason = 'PDF cũ chưa có kiểm tra theo trang. Hãy xử lý lại.'
                    WHERE processing_key LIKE '%:.pdf:%' OR
                          (processing_key IS NULL AND kind = 'document' AND lower(source) LIKE '%.pdf')""")
                db.execute("DELETE FROM grounded_cache")
                db.execute("DELETE FROM answer_cache")
                db.execute("UPDATE memory_state SET revision = revision + 1 WHERE id = 1")
                db.execute("PRAGMA user_version = 5")
            if db.execute("PRAGMA user_version").fetchone()[0] < 6:
                db.execute("ALTER TABLE memory_items ADD COLUMN review_report_json TEXT")
                db.execute("ALTER TABLE document_texts ADD COLUMN review_reason TEXT")
                db.execute("PRAGMA user_version = 6")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            semantic_tables = db.execute("""SELECT count(*) FROM sqlite_schema WHERE type = 'table'
                AND name IN ('embedding_values', 'embedding_links', 'memory_labels', 'semantic_state')""").fetchone()[0]
            if version < 7 or (version == 7 and semantic_tables != 4):
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_PATH.with_name("semantic_schema.sql").read_text(encoding="utf-8"))
            if db.execute("PRAGMA user_version").fetchone()[0] == 7:
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_PATH.with_name("chroma_migration.sql").read_text(encoding="utf-8"))
            if db.execute("PRAGMA user_version").fetchone()[0] < 9:
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_PATH.with_name("snapshot_schema.sql").read_text(encoding="utf-8"))
            if db.execute("PRAGMA user_version").fetchone()[0] < 10:
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_PATH.with_name("phase4_migration.sql").read_text(encoding="utf-8"))
            db.execute(ANALYSIS_SCHEMA)
            for statement in SCHEMA_PATH.with_name("table_schema.sql").read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    db.execute(statement)
            stored = {row[0] for row in db.execute("SELECT storage_name FROM documents")}
            # Thu hồi file chưa kịp gắn vào DB nếu tiến trình dừng giữa một lần ghi.
            for path in self.uploads.iterdir():
                if GENERATED_FILENAME.fullmatch(path.name) and path.name not in stored:
                    self.remove_upload(path)

    @staticmethod
    def link_legacy_memory(db: sqlite3.Connection) -> None:
        db.execute("ALTER TABLE memory_items ADD COLUMN processing_key TEXT REFERENCES document_texts(processing_key)")
        db.execute("ALTER TABLE memory_chunks ADD COLUMN chunk_position INTEGER")
        db.execute("CREATE INDEX memory_by_processing_key ON memory_items(processing_key)")
        # Chỉ liên kết mục đang tồn tại. CSDL cũ không lưu dấu vết để phân biệt tệp chưa học và tệp đã quên.
        for processed in db.execute("SELECT processing_key, chunks_json FROM document_texts"):
            key = processed["processing_key"]
            old_fingerprint = sha256(f"document:{key}".encode()).hexdigest()
            item = db.execute("SELECT id FROM memory_items WHERE kind = 'document' AND fingerprint = ?",
                              (old_fingerprint,)).fetchone()
            if item is None:
                continue
            rows = db.execute("SELECT id, text FROM memory_chunks WHERE memory_id = ? ORDER BY id",
                              (item["id"],)).fetchall()
            if [row["text"] for row in rows] != [chunk["text"] for chunk in json.loads(processed["chunks_json"])]:
                continue
            identity = key.split(":", 1)[1]
            fingerprint = sha256(f"document:{identity}".encode()).hexdigest()
            if db.execute("SELECT 1 FROM memory_items WHERE fingerprint = ?", (fingerprint,)).fetchone():
                continue
            db.execute("UPDATE memory_items SET fingerprint = ?, processing_key = ? WHERE id = ?",
                       (fingerprint, key, item["id"]))
            db.executemany("UPDATE memory_chunks SET text = '', chunk_position = ? WHERE id = ?",
                           [(position, row["id"]) for position, row in enumerate(rows)])
        db.execute("PRAGMA user_version = 3")

    def list_conversations(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM conversations ORDER BY id DESC")]

    def create_conversation(self, title: str) -> dict:
        with self.connect(write=True) as db:
            cursor = db.execute("INSERT INTO conversations (title) VALUES (?)", (title,))
            return dict(self.require_conversation(db, cursor.lastrowid))

    def get_conversation(self, conversation_id: int) -> dict:
        with self.connect() as db:
            conversation = dict(self.require_conversation(db, conversation_id))
            attachments = {}
            for attachment in db.execute(
                """SELECT a.message_id, a.document_id, a.filename, a.byte_size
                   FROM message_attachments a JOIN messages m ON m.id = a.message_id
                   WHERE m.conversation_id = ? ORDER BY a.position""", (conversation_id,),
            ):
                item = dict(attachment)
                attachments.setdefault(item.pop("message_id"), []).append(item)
            rows = db.execute(
                """SELECT m.id, m.role, m.content, b.blocks_json, m.sources_json, m.read_documents_json, m.created_at,
                          e.assessment_json, c.intent AS interpreted_question, c.clarification,
                          delivery.answer_origin, delivery.cache_kind
                   FROM messages m LEFT JOIN message_blocks b ON b.message_id=m.id
                   LEFT JOIN message_evidence e ON e.message_id = m.id
                   LEFT JOIN message_context c ON c.message_id = m.id AND m.role = 'assistant'
                   LEFT JOIN message_delivery delivery ON delivery.message_id=m.id AND m.role='assistant'
                   WHERE m.conversation_id = ? ORDER BY m.id""",
                (conversation_id,),
            )
            messages = []
            for row in rows:
                message = dict(row)
                message["blocks"] = json.loads(message.pop("blocks_json") or "[]")
                message["sources"] = json.loads(message.pop("sources_json"))
                message["read_documents"] = json.loads(message.pop("read_documents_json"))
                message["evidence"] = json.loads(message.pop("assessment_json") or "null")
                message["attachments"] = attachments.get(message["id"], [])
                messages.append(message)
            return {**conversation, "messages": messages, "pins": self.pins(db, conversation_id)}

    @staticmethod
    def pins(db, conversation_id: int) -> list[dict]:
        # Keep deleted pins visible until explicitly removed. Never widen the scope silently.
        return [dict(row) for row in db.execute("""SELECT p.document_id,
            coalesce(d.filename,'Tài liệu đã xóa') AS filename,coalesce(d.byte_size,0) AS byte_size
            FROM conversation_pins p LEFT JOIN documents d ON d.id=p.document_id
            WHERE p.conversation_id=? ORDER BY p.position""", (conversation_id,))]

    def set_pins(self, conversation_id: int, ids: list[int]) -> list[dict]:
        ids = list(dict.fromkeys(ids))
        with self.connect(write=True) as db:
            self.require_conversation(db, conversation_id)
            for document_id in ids:
                self.require_document(db, document_id)
            db.execute("DELETE FROM conversation_pins WHERE conversation_id=?", (conversation_id,))
            db.executemany("INSERT INTO conversation_pins VALUES (?,?,?)",
                           [(conversation_id,i,doc) for i,doc in enumerate(ids)])
            db.execute("UPDATE conversations SET document_id=NULL WHERE id=?", (conversation_id,))
            return self.pins(db, conversation_id)

    def last_turn(self, conversation_id: int) -> dict | None:
        with self.connect() as db:
            row = db.execute("""SELECT a.id,u.content AS question,c.intent,c.memory_revision,
                a.sources_json,e.assessment_json,d.answer_origin,t.action,t.reference_id,
                t.scope_json,t.rule_revision
                FROM messages a LEFT JOIN turn_context t ON t.message_id=a.id
                JOIN messages u ON u.id=coalesce(t.user_message_id,a.id-1) AND u.conversation_id=a.conversation_id
                LEFT JOIN message_context c ON c.message_id=u.id
                LEFT JOIN message_delivery d ON d.message_id=a.id
                LEFT JOIN message_evidence e ON e.message_id=a.id
                WHERE a.conversation_id=? AND a.role='assistant' AND u.role='user'
                AND NOT EXISTS(SELECT 1 FROM operational_messages o WHERE o.message_id=a.id)
                ORDER BY a.id DESC LIMIT 1""",(conversation_id,)).fetchone()
            return dict(row) if row else None

    def rename_conversation(self, conversation_id: int, title: str) -> dict:
        with self.connect(write=True) as db:
            self.require_conversation(db, conversation_id)
            db.execute("UPDATE conversations SET title = ? WHERE id = ?", (title, conversation_id))
            return dict(self.require_conversation(db, conversation_id))

    def delete_conversation(self, conversation_id: int) -> None:
        with self.connect(write=True) as db:
            self.require_conversation(db, conversation_id)
            db.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))

    def select_document(self, conversation_id: int, document_id: int | None) -> dict:
        with self.connect(write=True) as db:
            self.require_conversation(db, conversation_id)
            db.execute("DELETE FROM conversation_pins WHERE conversation_id=?", (conversation_id,))
            if document_id is not None:
                self.require_document(db, document_id)
            db.execute("UPDATE conversations SET document_id = ? WHERE id = ?", (document_id, conversation_id))
            return dict(self.require_conversation(db, conversation_id))

    def get_chat_context(self, conversation_id: int) -> sqlite3.Row:
        with self.connect() as db:
            return self.require_conversation(db, conversation_id, with_document=True)

    def recent_context(self, conversation_id: int, *, grounded: bool) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("""SELECT m.role, substr(m.content, 1, 600) AS content,
                    c.intent, c.scale, c.memory_revision, c.clarification,
                    COALESCE(delivery.answer_origin,
                        CASE WHEN EXISTS(SELECT 1 FROM messages a WHERE a.id=m.id+1 AND a.conversation_id=m.conversation_id
                                         AND a.role='assistant' AND json_array_length(a.sources_json)>0)
                             THEN 'memory' END) AS answer_origin
                FROM messages m LEFT JOIN message_context c ON c.message_id = m.id
                LEFT JOIN message_delivery delivery ON delivery.message_id=m.id
                WHERE m.conversation_id = ? AND
                    NOT EXISTS (SELECT 1 FROM operational_messages op WHERE op.message_id=m.id) AND
                    ((? = 1 AND m.role='user') OR (? = 0 AND c.mode='normal'))
                ORDER BY m.id DESC LIMIT 10""",
                (conversation_id, grounded, grounded)).fetchall()
            return [dict(row) for row in reversed(rows)]

    def latest_question_mode(self, conversation_id: int) -> str | None:
        with self.connect() as db:
            row = db.execute("""SELECT c.mode FROM messages m LEFT JOIN message_context c ON c.message_id=m.id
                WHERE m.conversation_id=? AND m.role='user'
                AND NOT EXISTS (SELECT 1 FROM operational_messages o WHERE o.message_id=m.id)
                ORDER BY m.id DESC LIMIT 1""",(conversation_id,)).fetchone()
            return row[0] if row else None

    @staticmethod
    def save_context(db, user_id: int, assistant_id: int, mode: str, reply: DocumentChatResponse,
                     revision: int | None = None) -> None:
        db.execute("INSERT INTO message_context VALUES (?, ?, ?, ?, ?, ?)",
                   (user_id, mode, reply.interpreted_question, reply.verified_scale, revision, reply.clarification))
        db.execute("INSERT INTO message_context(message_id,mode,intent,clarification) VALUES (?, ?, ?, ?)",
                   (assistant_id, mode, reply.interpreted_question, reply.clarification))

    def get_cached_answer(self, conversation_id: int, document_id: int, cache_key: str) -> str | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT response_json FROM answer_cache WHERE conversation_id = ? AND document_id = ? AND cache_key = ?",
                (conversation_id, document_id, cache_key),
            ).fetchone()
            return row[0] if row is not None else None

    def save_exchange(self, snapshot: sqlite3.Row, question: str, reply: DocumentChatResponse,
                      cache_key: str | None, *, memory_revision: int | None = None) -> None:
        conversation_id = snapshot["id"]
        document_id = snapshot["document_id"]
        sources = json.dumps([source.model_dump() for source in reply.sources], ensure_ascii=False)
        with self.connect(write=True) as db:
            current = self.require_conversation(db, conversation_id, with_document=True)
            # Ollama chạy ngoài giao dịch. Kiểm tra lại tài liệu trước khi lưu kết quả trả về.
            if (current["document_id"], current["revision"]) != (document_id, snapshot["revision"]):
                raise RepositoryError("Tài liệu đã thay đổi trong lúc trả lời. Hãy gửi lại câu hỏi.", 409)
            if memory_revision is not None and db.execute(
                "SELECT revision FROM memory_state WHERE id = 1"
            ).fetchone()[0] != memory_revision:
                raise RepositoryError("Memory vừa thay đổi. Hãy gửi lại câu hỏi.", 409)

            user_id = db.execute("INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', ?)",
                                 (conversation_id, question)).lastrowid
            message_id = db.execute(
                """INSERT INTO messages (conversation_id, role, content, document_id, sources_json)
                   VALUES (?, 'assistant', ?, ?, ?)""",
                (conversation_id, reply.answer, document_id, sources),
            ).lastrowid
            self.save_evidence(db, message_id, reply)
            self.save_context(db, user_id, message_id, "normal" if document_id is None else "grounded",
                              reply, memory_revision)
            if cache_key and reply.sources:
                db.execute(
                    """INSERT OR IGNORE INTO answer_cache (conversation_id, document_id, cache_key, response_json)
                       VALUES (?, ?, ?, ?)""",
                    (conversation_id, document_id, cache_key, reply.model_dump_json()),
                )

    @staticmethod
    def save_evidence(db, message_id: int, reply: DocumentChatResponse) -> None:
        if reply.blocks:
            db.execute("INSERT INTO message_blocks VALUES (?, ?)", (message_id, json.dumps(reply.blocks, ensure_ascii=False)))
        if reply.evidence:
            db.execute("INSERT INTO message_evidence VALUES (?, ?)", (message_id, reply.evidence.model_dump_json()))
        if reply.answer_origin or reply.cache_kind:
            db.execute("INSERT INTO message_delivery VALUES (?, ?, ?)", (message_id, reply.answer_origin, reply.cache_kind))

    def list_documents(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT d.id, d.filename, d.byte_size, d.revision, d.created_at,
                          (SELECT id FROM memory_items m
                           WHERE m.processing_key = d.processing_key
                           ORDER BY m.id LIMIT 1) AS memory_id
                   FROM documents d ORDER BY d.id DESC"""
            )
            return [dict(row) for row in rows]

    def get_processed_document(self, processing_key: str) -> sqlite3.Row | None:
        with self.connect() as db:
            return db.execute("SELECT * FROM document_texts WHERE processing_key = ?", (processing_key,)).fetchone()

    def find_duplicate_document(self, db, content_hash: str):
        records = db.execute(
            """SELECT d.* FROM documents d JOIN document_texts t USING(processing_key)
               WHERE t.content_sha256 = ? ORDER BY d.id""", (content_hash,),
        )
        return next((record for record in records if self.upload_path(record["storage_name"]).is_file()), None)

    def check_document_name(self, db, filename: str, independent: bool) -> None:
        if not independent and db.execute(
            "SELECT 1 FROM documents WHERE filename = ? COLLATE NOCASE", (filename,)
        ).fetchone():
            raise RepositoryError("A document with this name already exists. Choose Replace or create an independent document.",
                                  409, code="document_name_conflict")

    def cleanup_uploads(self) -> None:
        with self.connect() as db:
            stored = {row[0] for row in db.execute("SELECT storage_name FROM documents")}
        candidates = [path for path in self.uploads.iterdir()
                      if GENERATED_FILENAME.fullmatch(path.name) and path.name not in stored]
        if candidates:
            # Recheck under the write lock against files published by another transaction.
            with self.connect(write=True) as db:
                for path in candidates:
                    if not db.execute("SELECT 1 FROM documents WHERE storage_name=?", (path.name,)).fetchone():
                        self.remove_upload(path)

    @staticmethod
    def save_processed_document(db, processed: dict, *, refresh: bool = False) -> None:
        if refresh:
            db.execute("DELETE FROM document_analysis WHERE processing_key=?", (processed["processing_key"],))
        conflict = """DO UPDATE SET extracted_text = excluded.extracted_text, chunks_json = excluded.chunks_json,
            pages_json = excluded.pages_json, report_json = excluded.report_json, review_reason = NULL""" if refresh else "DO NOTHING"
        saved = db.execute(
            f"""INSERT INTO document_texts
                    (processing_key, content_sha256, extracted_text, chunks_json, pages_json, report_json)
                VALUES (:processing_key, :content_sha256, :extracted_text, :chunks_json, :pages_json, :report_json)
                ON CONFLICT(processing_key) {conflict}""", processed,
        )

        if saved.rowcount:
            key = processed["processing_key"]
            if refresh:
                db.execute("DELETE FROM document_tables WHERE processing_key=?", (key,))
            tables = {}
            for pos, chunk in enumerate(json.loads(processed["chunks_json"])):
                if row := chunk.get("table_row"):
                    table = tables.setdefault(row["number"], (chunk["page"], row["columns"], [], pos))
                    table[2].append(row["cells"])
            db.executemany("INSERT INTO document_tables VALUES (?,?,?,?,?,?)", [
                (key, number, page, json.dumps(headers, ensure_ascii=False),
                 json.dumps(rows, ensure_ascii=False), pos)
                for number, (page, headers, rows, pos) in tables.items()
            ])

    def delete_document(self, document_id: int) -> None:
        with self.connect(write=True) as db:
            document = self.require_document(db, document_id)
            self.retire_document(db, document)
            db.execute("DELETE FROM documents WHERE id = ?", (document_id,))
            self.delete_unused_text(db, document["processing_key"])
        self.remove_upload(self.uploads / document["storage_name"])

    def retire_document(self, db, document) -> None:
        key = document["processing_key"]
        identity_referenced = db.execute("SELECT 1 FROM documents WHERE processing_key = ? AND id <> ?",
                                         (key, document["id"])).fetchone()
        self.invalidate_history(db, document["id"], None if identity_referenced else key)
        if not identity_referenced:
            db.execute("DELETE FROM memory_items WHERE processing_key = ?", (key,))
            self.delete_unused_text(db, key)
        db.execute("UPDATE memory_state SET revision=revision+1 WHERE id=1")
        db.execute("UPDATE semantic_state SET generation=generation+1 WHERE id=1")
        db.execute("DELETE FROM answer_cache WHERE document_id = ?", (document["id"],))
        db.execute("DELETE FROM grounded_cache")
        if hasattr(self, "user_id"):
            db.execute("DELETE FROM semantic_answer_cache")

    @staticmethod
    def invalidate_history(db, document_id: int, orphan_key: str | None) -> None:
        affected = """SELECT m.id FROM messages m WHERE m.role='assistant' AND
            (m.document_id=? OR EXISTS (SELECT 1 FROM json_each(m.sources_json) s
                WHERE json_extract(s.value,'$.document_id')=? OR json_extract(s.value,'$.processing_key')=?)
             OR (json_array_length(m.read_documents_json)>0 AND EXISTS (SELECT 1 FROM message_attachments a
                 WHERE a.message_id=m.id-1 AND a.document_id=?)))"""
        params = (document_id, document_id, orphan_key, document_id)
        db.execute(f"""INSERT OR IGNORE INTO operational_messages
            SELECT id FROM messages WHERE id IN ({affected}) OR id IN (SELECT id-1 FROM ({affected}))""",
                   params * 2)
        db.execute(f"DELETE FROM message_evidence WHERE message_id IN ({affected})", params)
        db.execute(f"UPDATE messages SET sources_json='[]' WHERE id IN ({affected})", params)
        db.execute("UPDATE message_attachments SET document_id=NULL WHERE document_id=?", (document_id,))

    @staticmethod
    def require_conversation(db: sqlite3.Connection, conversation_id: int, *, with_document: bool = False) -> sqlite3.Row:
        query = "SELECT * FROM conversations WHERE id = ?"
        if with_document:
            query = """SELECT c.*, d.filename, d.revision, d.processing_key
                       FROM conversations c LEFT JOIN documents d ON c.document_id = d.id WHERE c.id = ?"""
        row = db.execute(query, (conversation_id,)).fetchone()
        if row is None:
            raise RepositoryError("Không tìm thấy cuộc trò chuyện.")
        return row

    @staticmethod
    def require_document(db: sqlite3.Connection, document_id: int) -> sqlite3.Row:
        row = db.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
        if row is None:
            raise RepositoryError("Không tìm thấy tài liệu.")
        return row

    @staticmethod
    def delete_unused_text(db: sqlite3.Connection, processing_key: str) -> None:
        db.execute(
            """DELETE FROM document_texts WHERE processing_key = ?
               AND NOT EXISTS (SELECT 1 FROM documents WHERE processing_key = ?)
               AND NOT EXISTS (SELECT 1 FROM memory_items WHERE processing_key = ?)""",
            (processing_key, processing_key, processing_key),
        )

    @staticmethod
    def remove_upload(path: Path) -> None:
        if GENERATED_FILENAME.fullmatch(path.name):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Chưa xóa được file gốc %s, sẽ thử lại khi khởi động.", path.name)

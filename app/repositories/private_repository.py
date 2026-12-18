import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from app.repositories.chat_repository import ANALYSIS_SCHEMA, ChatRepository


SCHEMA = Path(__file__).with_name("private_schema.sql").read_text(encoding="utf-8")
INSPECTOR_SCHEMA = Path(__file__).with_name("inspector_schema.sql").read_text(encoding="utf-8")
EXTRA_SCHEMA = "\n".join(Path(__file__).with_name(name).read_text(encoding="utf-8")
                         for name in ("cache_schema.sql", "conversation_schema.sql", "table_schema.sql"))
OBJECTS = frozenset(re.findall(r'^CREATE (?:VIRTUAL )?(?:TABLE|INDEX|TRIGGER) (?:IF NOT EXISTS )?"?([a-z_]+)',
                              SCHEMA + "\n" + INSPECTOR_SCHEMA + "\n" + EXTRA_SCHEMA, re.M)) | {"memory_index_docsize", "document_analysis"}
SQL_TOKEN = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|:[a-zA-Z_]\w*|[a-zA-Z_]\w*")
RESOURCE_TABLES = ("documents", "conversations", "messages", "memory_items", "memory_chunks", "dynamic_rules")
ID_SPAN = 1 << 32
MAX_USER_ID = (1 << 20) - 1


class PrivateSQL:
    """Map trusted repository SQL to the authenticated account's namespace."""

    def __init__(self, connection: sqlite3.Connection, prefix: str):
        self.connection = connection
        self.prefix = prefix

    def compile(self, sql: str) -> str:
        def qualify(match: re.Match) -> str:
            token = match[0]
            if token in OBJECTS:
                return self.prefix + token
            if token.startswith('"') and token[1:-1] in OBJECTS:
                return f'"{self.prefix}{token[1:-1]}"'
            return token

        return SQL_TOKEN.sub(qualify, sql)

    def execute(self, sql: str, parameters=()):
        return self.connection.execute(self.compile(sql), parameters)

    def executemany(self, sql: str, parameters):
        return self.connection.executemany(self.compile(sql), parameters)

    def authorize(self, action, object_name, column, database, source):
        if action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            if object_name and object_name.startswith(self.prefix) and database in {"main", None}:
                return sqlite3.SQLITE_OK
            if object_name == "json_each" and action == sqlite3.SQLITE_READ:
                return sqlite3.SQLITE_OK
            # FTS5 declares its virtual table through SQLite's internal schema API.
            if object_name in {"sqlite_master", "sqlite_schema"} and action == sqlite3.SQLITE_UPDATE:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_TRANSACTION,
                      sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and object_name == "data_version" and column is None:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY


class PrivateRepository(ChatRepository):
    def __init__(self, database: Path, data_dir: Path, user_id: int):
        if not 1 <= user_id <= MAX_USER_ID:
            raise ValueError("Invalid account scope")
        self.user_id = user_id
        self.prefix = f"account_{user_id}_"
        self.private_directory = data_dir / "accounts" / str(user_id)
        super().__init__(database, self.private_directory / "uploads")

    @contextmanager
    def connect(self, *, write: bool = False):
        with super().connect(write=write) as connection:
            scoped = PrivateSQL(connection, self.prefix)
            connection.set_authorizer(scoped.authorize)
            try:
                yield scoped
            finally:
                connection.set_authorizer(None)

    def initialize(self) -> None:
        self.uploads.mkdir(parents=True, exist_ok=True)
        with super().connect(write=True) as db:
            marker = f"{self.prefix}memory_state"
            if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (marker,)).fetchone():
                self._migrate_document_lifecycle(db)
                self._migrate_inspector(db)
                db.execute(PrivateSQL(db, self.prefix).compile(ANALYSIS_SCHEMA))
                self._extra_schema(db)
                return
            private = PrivateSQL(db, self.prefix)
            # sqlite3.executescript implicitly commits, so provision inside the
            # active transaction using complete_statement for trigger bodies.
            buffer = ""
            schema = private.compile(SCHEMA).replace("content='memory_chunks'",
                                                      f"content='{self.prefix}memory_chunks'")
            for line in schema.splitlines(keepends=True):
                buffer += line
                if sqlite3.complete_statement(buffer):
                    db.execute(buffer)
                    buffer = ""
            if buffer.strip():
                raise ValueError("Incomplete private database schema")
            lower = self.user_id * ID_SPAN
            upper = lower + ID_SPAN
            for table in RESOURCE_TABLES:
                name = self.prefix + table
                db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", (name, lower))
                db.execute(f"""CREATE TRIGGER {name}_id_range AFTER INSERT ON {name}
                    WHEN new.id <= {lower} OR new.id >= {upper}
                    BEGIN SELECT RAISE(ABORT,'Account resource ID exhausted'); END""")
            self._migrate_inspector(db)
            db.execute(private.compile(ANALYSIS_SCHEMA))
            self._extra_schema(db)

    def _extra_schema(self, db) -> None:
        statement = ""
        for line in PrivateSQL(db, self.prefix).compile(EXTRA_SCHEMA).splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                db.execute(statement)
                statement = ""
        if statement.strip():
            raise ValueError("Incomplete workspace schema")

    def _migrate_inspector(self, db) -> None:
        table = self.prefix + "developer_turns"
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone():
            return
        scoped = PrivateSQL(db, self.prefix)
        for statement in INSPECTOR_SCHEMA.split(";"):
            if statement.strip():
                scoped.execute(statement)
        lower = self.user_id * ID_SPAN
        upper = lower + ID_SPAN
        db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", (table, lower))
        db.execute(f"""CREATE TRIGGER {table}_id_range AFTER INSERT ON {table}
            WHEN new.id <= {lower} OR new.id >= {upper}
            BEGIN SELECT RAISE(ABORT,'Developer record ID exhausted'); END""")

    def _migrate_document_lifecycle(self, db) -> None:
        marker = f"{self.prefix}document_texts_by_content_hash"
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='index' AND name=?", (marker,)).fetchone():
            return
        private = PrivateSQL(db, self.prefix)
        orphaned = private.execute("""SELECT processing_key FROM memory_items i WHERE kind='document'
            AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.processing_key=i.processing_key)""").fetchall()
        for (key,) in orphaned:
            if key is not None:
                self.invalidate_history(private, None, key)
        private.execute("""UPDATE memory_items AS i SET review_reason=?
            WHERE kind='document' AND review_reason IS NULL
            AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.processing_key=i.processing_key)""",
                        ("Không xác minh được tài liệu hiện hành cho mục Memory cũ.",))
        private.execute("CREATE INDEX document_texts_by_content_hash ON document_texts(content_sha256)")
        if orphaned:
            private.execute("UPDATE memory_state SET revision=revision+1 WHERE id=1")
            private.execute("UPDATE semantic_state SET generation=generation+1 WHERE id=1")
            for statement in ("DELETE FROM grounded_cache", "DELETE FROM answer_cache",
                              "DELETE FROM semantic_answer_cache"):
                private.execute(statement)

import sqlite3
from pathlib import Path
from time import time

from app.repositories.chat_repository import ChatRepository
from app.repositories.private_repository import MAX_USER_ID


SCHEMA_VERSION = 11
WINDOW = 300
PUBLIC_USER = ("id", "username", "email", "created_at")
SCHEMA = (
    f"""CREATE TABLE users (
        id INTEGER PRIMARY KEY AUTOINCREMENT CHECK(id BETWEEN 1 AND {MAX_USER_ID}),
        username TEXT NOT NULL UNIQUE,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        created_at INTEGER NOT NULL DEFAULT (unixepoch()),
        updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
        is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1))
    )""",
    """CREATE TABLE sessions (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        token_hash TEXT NOT NULL UNIQUE,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        revoked_at INTEGER
    )""",
    "CREATE INDEX sessions_by_user ON sessions(user_id)",
    "CREATE INDEX sessions_by_expiry ON sessions(expires_at)",
    """CREATE TABLE login_limits (
        identity TEXT PRIMARY KEY,
        window INTEGER NOT NULL,
        attempts INTEGER NOT NULL
    )""",
)


class AuthRepository:
    def __init__(self, database: Path):
        self.store = ChatRepository(database, database.parent)

    def initialize(self) -> None:
        self.store.database.parent.mkdir(parents=True, exist_ok=True)
        with self.store.connect(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            if not 0 <= version < SCHEMA_VERSION:
                raise ValueError("Unsupported database schema version")
            for statement in SCHEMA:
                db.execute(statement)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def create(self, username: str, email: str, encoded: str) -> dict | None:
        with self.store.connect(write=True) as db:
            try:
                row = db.execute("""INSERT INTO users(username,email,password_hash) VALUES (?,?,?)
                    RETURNING id,username,email,created_at""", (username, email, encoded)).fetchone()
            except sqlite3.IntegrityError as error:
                if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    return None
                raise
            return dict(row)

    def login_candidate(self, identity: str):
        with self.store.connect() as db:
            column = "email" if "@" in identity else "username"
            return db.execute(f"SELECT * FROM users WHERE {column}=?", (identity,)).fetchone()

    def reserve_attempt(self, identity: str, address: str, *, registration: bool = False) -> bool:
        now = int(time())
        window = now // WINDOW
        limits = [(f"register:{address}", 10)] if registration else [(f"ip:{address}", 30), (f"account:{identity}", 8)]
        with self.store.connect(write=True) as db:
            db.execute("DELETE FROM login_limits WHERE window < ?", (window - 1,))
            for key, cap in limits:
                row = db.execute("SELECT attempts FROM login_limits WHERE identity=? AND window=?",
                                 (key, window)).fetchone()
                if row and row[0] >= cap:
                    return False
            for key, _ in limits:
                db.execute("""INSERT INTO login_limits VALUES (?,?,1) ON CONFLICT(identity) DO UPDATE SET
                    attempts=CASE WHEN login_limits.window=excluded.window THEN login_limits.attempts+1 ELSE 1 END,
                    window=excluded.window""", (key, window))
        return True

    def start_session(self, user_id: int, digest: str, ttl: int, previous: str | None,
                      current_hash: str, new_hash: str | None) -> bool:
        now = int(time())
        with self.store.connect(write=True) as db:
            user = db.execute("SELECT 1 FROM users WHERE id=? AND is_active=1 AND password_hash=?",
                              (user_id, current_hash)).fetchone()
            if not user:
                return False
            if previous:
                db.execute("UPDATE sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL", (now, previous))
            db.execute("DELETE FROM sessions WHERE expires_at < ?", (now - 7 * 86400,))
            if new_hash:
                db.execute("UPDATE users SET password_hash=?,updated_at=? WHERE id=?", (new_hash, now, user_id))
            db.execute("INSERT INTO sessions(user_id,token_hash,created_at,expires_at) VALUES(?,?,?,?)",
                       (user_id, digest, now, now + ttl))
        return True

    def session_user(self, digest: str) -> dict | None:
        with self.store.connect() as db:
            row = db.execute("""SELECT u.id,u.username,u.email,u.created_at FROM sessions s
                JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.revoked_at IS NULL
                AND s.expires_at>? AND u.is_active=1""", (digest, int(time()))).fetchone()
            return dict(row) if row else None

    def revoke(self, digest: str) -> None:
        with self.store.connect(write=True) as db:
            db.execute("UPDATE sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
                       (int(time()), digest))

    def active_owners(self) -> list[int]:
        with self.store.connect() as db:
            return [row[0] for row in db.execute("SELECT id FROM users WHERE is_active=1")]

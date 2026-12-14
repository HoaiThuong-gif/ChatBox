from app.repositories.chat_repository import ChatRepository, RepositoryError
from app.services.developer_debug import evidence

PRIORITY = {"block_topic": 300, "require_sources": 200, "style": 100}


class RuleRepository:
    def __init__(self, repo: ChatRepository) -> None:
        self.repo = repo

    @staticmethod
    def revision(db) -> int:
        return db.execute("SELECT revision FROM rule_state WHERE id=1").fetchone()[0]

    @classmethod
    def check_revision(cls, db, expected: int | None) -> None:
        if expected is None:
            return
        actual = cls.revision(db)
        evidence("rule_revision", expected=expected, actual=actual,
                 status="matched" if actual == expected else "mismatch")
        if actual != expected:
            raise RepositoryError("Quy tắc vừa thay đổi. Hãy gửi lại câu hỏi.", 409)

    def snapshot(self, conversation_id: int | None, *, include_inactive: bool = False) -> tuple[int, list[dict]]:
        with self.repo.connect() as db:
            rows = db.execute("""SELECT * FROM dynamic_rules
                WHERE (conversation_id IS NULL OR conversation_id = ?)
                  AND (active OR ?) ORDER BY priority DESC, id""", (conversation_id, include_inactive))
            return self.revision(db), [dict(row) for row in rows]

    def delete(self, rule_id: int, version: int | None = None) -> None:
        with self.repo.connect(write=True) as db:
            self.require_rule(db, rule_id, version)
            db.execute("DELETE FROM dynamic_rules WHERE id=?", (rule_id,))

    @staticmethod
    def require_rule(db, rule_id: int, version: int | None):
        row = db.execute("SELECT * FROM dynamic_rules WHERE id=?", (rule_id,)).fetchone()
        if row is None:
            raise RepositoryError("Không tìm thấy quy tắc động.")
        if version is not None and version != row["version"]:
            raise RepositoryError("Quy tắc đã được cập nhật. Hãy tải lại.", 409)
        return row

    def change(self, model, rule_id: int | None = None) -> dict:
        with self.repo.connect(write=True) as db:
            existing = None
            if rule_id is not None:
                existing = self.require_rule(db, rule_id, model.version)
            scope = model.conversation_id
            if scope is not None:
                self.repo.require_conversation(db, scope)
            if model.active:
                conflict = db.execute("""SELECT id FROM dynamic_rules
                    WHERE id IS NOT ? AND active AND kind = ?
                      AND (conversation_id IS NULL OR ? IS NULL OR conversation_id = ?)
                      AND (kind = 'style' OR value = ?) LIMIT 1""",
                    (rule_id, model.kind, scope, scope, model.value)).fetchone()
                if conflict:
                    raise RepositoryError(f"Quy tắc trùng hoặc xung đột với quy tắc #{conflict[0]}. Hãy sửa hoặc tắt quy tắc đó.", 409)
            values = (model.original, model.kind, model.value, scope, PRIORITY[model.kind], int(model.active))
            if existing:
                db.execute("""UPDATE dynamic_rules SET original=?, kind=?, value=?, conversation_id=?, priority=?,
                    active=?, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?""", (*values, rule_id))
            else:
                rule_id = db.execute("""INSERT INTO dynamic_rules
                    (original,kind,value,conversation_id,priority,active) VALUES (?,?,?,?,?,?)""", values).lastrowid
            return dict(db.execute("SELECT * FROM dynamic_rules WHERE id=?", (rule_id,)).fetchone())

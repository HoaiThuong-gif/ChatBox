CREATE TABLE rule_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL
);
INSERT INTO rule_state VALUES (1, 0);

CREATE TABLE dynamic_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    original TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('block_topic', 'require_sources', 'style')),
    value TEXT NOT NULL,
    conversation_id INTEGER REFERENCES conversations(id) ON DELETE CASCADE,
    priority INTEGER NOT NULL,
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX dynamic_rules_by_scope ON dynamic_rules(conversation_id, active);

CREATE TRIGGER dynamic_rules_insert AFTER INSERT ON dynamic_rules BEGIN
    UPDATE rule_state SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER dynamic_rules_update AFTER UPDATE ON dynamic_rules BEGIN
    UPDATE rule_state SET revision = revision + 1 WHERE id = 1;
END;
CREATE TRIGGER dynamic_rules_delete AFTER DELETE ON dynamic_rules BEGIN
    UPDATE rule_state SET revision = revision + 1 WHERE id = 1;
END;

CREATE TABLE operational_messages (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE
);
CREATE TABLE message_delivery (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    answer_origin TEXT,
    cache_kind TEXT
);

CREATE TABLE semantic_answer_cache (
    id TEXT PRIMARY KEY,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    partition TEXT NOT NULL,
    original_question TEXT NOT NULL,
    effective_question TEXT NOT NULL,
    canonical_question TEXT NOT NULL,
    dependencies_json TEXT NOT NULL CHECK (json_valid(dependencies_json)),
    response_json TEXT NOT NULL CHECK (json_valid(response_json)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX semantic_answers_by_partition ON semantic_answer_cache(partition);
CREATE INDEX semantic_answers_by_age ON semantic_answer_cache(created_at);

-- The older keys do not attest to the rule set or generation model.
DELETE FROM grounded_cache;
DELETE FROM answer_cache;
PRAGMA user_version = 10;

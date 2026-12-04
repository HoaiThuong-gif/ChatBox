CREATE TABLE IF NOT EXISTS developer_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER REFERENCES conversations(id) ON DELETE CASCADE,
    message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    endpoint TEXT NOT NULL,
    status TEXT NOT NULL,
    elapsed_ms REAL NOT NULL,
    question TEXT,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json))
);

CREATE INDEX IF NOT EXISTS developer_turns_by_time ON developer_turns(created_at);

CREATE TABLE IF NOT EXISTS developer_exact_metadata (
    conversation_id INTEGER NOT NULL,
    cache_key TEXT NOT NULL,
    question TEXT NOT NULL,
    dependencies_json TEXT NOT NULL CHECK(json_valid(dependencies_json)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(conversation_id, cache_key),
    FOREIGN KEY(conversation_id, cache_key)
        REFERENCES grounded_cache(conversation_id, cache_key) ON DELETE CASCADE
);

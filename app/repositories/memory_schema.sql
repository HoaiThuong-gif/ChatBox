CREATE TABLE IF NOT EXISTS message_attachments (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    filename TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    PRIMARY KEY (message_id, position)
);

CREATE TABLE IF NOT EXISTS memory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('document', 'note')),
    source TEXT NOT NULL,
    conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS memory_chunks (
    id INTEGER PRIMARY KEY,
    memory_id INTEGER NOT NULL REFERENCES memory_items(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    page INTEGER,
    context TEXT NOT NULL,
    terms TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_by_memory ON memory_chunks(memory_id);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_index USING fts5(terms, content='memory_chunks', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS memory_index_insert AFTER INSERT ON memory_chunks BEGIN
    INSERT INTO memory_index(rowid, terms) VALUES (new.id, new.terms);
END;
CREATE TRIGGER IF NOT EXISTS memory_index_delete AFTER DELETE ON memory_chunks BEGIN
    INSERT INTO memory_index(memory_index, rowid, terms) VALUES ('delete', old.id, old.terms);
END;

CREATE TABLE IF NOT EXISTS memory_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO memory_state VALUES (1, 0);

CREATE TABLE IF NOT EXISTS grounded_cache (
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    cache_key TEXT NOT NULL,
    response_json TEXT NOT NULL,
    PRIMARY KEY (conversation_id, cache_key)
);


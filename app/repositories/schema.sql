CREATE TABLE IF NOT EXISTS document_texts (
    processing_key TEXT PRIMARY KEY,
    content_sha256 TEXT NOT NULL,
    extracted_text TEXT NOT NULL,
    chunks_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    storage_name TEXT NOT NULL UNIQUE,
    byte_size INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    processing_key TEXT NOT NULL REFERENCES document_texts(processing_key),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    sources_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS answer_cache (
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    cache_key TEXT NOT NULL,
    response_json TEXT NOT NULL,
    PRIMARY KEY (conversation_id, document_id, cache_key)
);

CREATE INDEX IF NOT EXISTS messages_by_conversation ON messages(conversation_id, id);
CREATE INDEX IF NOT EXISTS messages_by_document ON messages(document_id);
CREATE INDEX IF NOT EXISTS conversations_by_document ON conversations(document_id);
CREATE INDEX IF NOT EXISTS documents_by_processing_key ON documents(processing_key);
CREATE INDEX IF NOT EXISTS cache_by_document ON answer_cache(document_id);

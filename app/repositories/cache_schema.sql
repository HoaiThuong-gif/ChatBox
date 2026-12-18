CREATE TABLE IF NOT EXISTS cache_profiles (
    id INTEGER PRIMARY KEY,
    entry TEXT NOT NULL UNIQUE REFERENCES semantic_answer_cache(id) ON DELETE CASCADE,
    intent_json TEXT NOT NULL,
    rag_ms REAL
);
CREATE VIRTUAL TABLE IF NOT EXISTS cache_questions USING fts5(
    question, tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS cache_profiles_delete AFTER DELETE ON cache_profiles
BEGIN
    DELETE FROM cache_questions WHERE rowid=old.rowid;
END;
CREATE TABLE IF NOT EXISTS cache_lookups (
    id INTEGER PRIMARY KEY,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    cache_id TEXT,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    lookup_ms REAL NOT NULL,
    saved_ms REAL,
    rag_ms REAL,
    detail_json TEXT
);
CREATE INDEX IF NOT EXISTS cache_lookup_time ON cache_lookups(created_at);
CREATE INDEX IF NOT EXISTS cache_lookup_entry ON cache_lookups(cache_id);
CREATE INDEX IF NOT EXISTS cache_partition_time ON semantic_answer_cache(partition, created_at);

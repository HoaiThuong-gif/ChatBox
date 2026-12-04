CREATE TABLE IF NOT EXISTS embedding_values (
    model_version TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    vector BLOB NOT NULL CHECK (length(vector) = 4 * dimensions),
    PRIMARY KEY (model_version, input_hash)
);

CREATE TABLE IF NOT EXISTS embedding_links (
    chunk_id INTEGER PRIMARY KEY REFERENCES memory_chunks(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    processing_key TEXT,
    model_version TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    FOREIGN KEY (model_version, input_hash) REFERENCES embedding_values ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS memory_labels (
    memory_id INTEGER PRIMARY KEY REFERENCES memory_items(id) ON DELETE CASCADE,
    metadata_json TEXT NOT NULL CHECK (json_valid(metadata_json))
);

CREATE TABLE IF NOT EXISTS semantic_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generation INTEGER NOT NULL
);
INSERT OR IGNORE INTO semantic_state VALUES (1, 0);

CREATE TRIGGER IF NOT EXISTS semantic_refresh AFTER UPDATE OF processing_key, review_reason ON memory_items
WHEN OLD.processing_key IS NOT NEW.processing_key OR OLD.review_reason IS NOT NEW.review_reason
BEGIN
    DELETE FROM embedding_links WHERE chunk_id IN (SELECT id FROM memory_chunks WHERE memory_id = NEW.id);
    DELETE FROM memory_labels WHERE memory_id = NEW.id;
END;

PRAGMA user_version = 7;

DROP TRIGGER IF EXISTS semantic_refresh;
DROP TABLE embedding_links;
ALTER TABLE embedding_values RENAME TO embedding_import;

CREATE TABLE embedding_links (
    chunk_id INTEGER PRIMARY KEY REFERENCES memory_chunks(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    processing_key TEXT,
    model_version TEXT NOT NULL,
    input_hash TEXT NOT NULL
);
CREATE INDEX embedding_links_by_vector ON embedding_links(model_version, input_hash);

CREATE TRIGGER semantic_refresh AFTER UPDATE OF processing_key, review_reason ON memory_items
WHEN OLD.processing_key IS NOT NEW.processing_key OR OLD.review_reason IS NOT NEW.review_reason
BEGIN
    DELETE FROM embedding_links WHERE chunk_id IN (SELECT id FROM memory_chunks WHERE memory_id = NEW.id);
    DELETE FROM memory_labels WHERE memory_id = NEW.id;
END;

UPDATE semantic_state SET generation = generation + 1 WHERE id = 1;
DELETE FROM grounded_cache;
DELETE FROM answer_cache;
PRAGMA user_version = 8;

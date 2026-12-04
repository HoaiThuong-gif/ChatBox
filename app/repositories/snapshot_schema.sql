CREATE TABLE IF NOT EXISTS memory_exports (
    memory_id INTEGER PRIMARY KEY REFERENCES memory_items(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL DEFAULT 1,
    exported_revision INTEGER,
    error TEXT
);

CREATE TRIGGER IF NOT EXISTS memory_export_insert AFTER INSERT ON memory_items BEGIN
    INSERT INTO memory_exports(memory_id) VALUES (NEW.id);
END;
CREATE TRIGGER IF NOT EXISTS memory_export_update AFTER UPDATE OF source, processing_key, review_reason, review_report_json ON memory_items BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS memory_export_label_insert AFTER INSERT ON memory_labels BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id = NEW.memory_id;
END;
CREATE TRIGGER IF NOT EXISTS memory_export_label_delete AFTER DELETE ON memory_labels BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id = OLD.memory_id;
END;
CREATE TRIGGER IF NOT EXISTS memory_export_link_insert AFTER INSERT ON embedding_links BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL
        WHERE memory_id = (SELECT memory_id FROM memory_chunks WHERE id = NEW.chunk_id);
END;
CREATE TRIGGER IF NOT EXISTS memory_export_link_delete AFTER DELETE ON embedding_links BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL
        WHERE memory_id = (SELECT memory_id FROM memory_chunks WHERE id = OLD.chunk_id);
END;
CREATE TRIGGER IF NOT EXISTS memory_export_link_update AFTER UPDATE ON embedding_links
WHEN OLD.model_version <> NEW.model_version OR OLD.input_hash <> NEW.input_hash BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL
        WHERE memory_id = (SELECT memory_id FROM memory_chunks WHERE id = NEW.chunk_id);
END;
CREATE TRIGGER IF NOT EXISTS memory_export_document_insert AFTER INSERT ON documents BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id IN (
        SELECT id FROM memory_items WHERE substr(processing_key, instr(processing_key, ':') + 1)
                                        = substr(NEW.processing_key, instr(NEW.processing_key, ':') + 1)
    );
END;
CREATE TRIGGER IF NOT EXISTS memory_export_document_delete AFTER DELETE ON documents BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id IN (
        SELECT id FROM memory_items WHERE substr(processing_key, instr(processing_key, ':') + 1)
                                        = substr(OLD.processing_key, instr(OLD.processing_key, ':') + 1)
    );
END;
CREATE TRIGGER IF NOT EXISTS memory_export_document_update AFTER UPDATE ON documents BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id IN (
        SELECT id FROM memory_items WHERE substr(processing_key, instr(processing_key, ':') + 1) IN (
            substr(OLD.processing_key, instr(OLD.processing_key, ':') + 1),
            substr(NEW.processing_key, instr(NEW.processing_key, ':') + 1)
        )
    );
END;

INSERT OR IGNORE INTO memory_exports(memory_id) SELECT id FROM memory_items;

CREATE TABLE IF NOT EXISTS message_evidence (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    assessment_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS message_context (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK (mode IN ('normal', 'grounded')),
    intent TEXT,
    scale TEXT,
    memory_revision INTEGER,
    clarification TEXT
);

CREATE TABLE IF NOT EXISTS memory_export_retries (
    memory_id INTEGER PRIMARY KEY REFERENCES memory_exports(memory_id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    attempts INTEGER NOT NULL,
    retry_at REAL NOT NULL,
    reason TEXT NOT NULL
);

PRAGMA user_version = 9;

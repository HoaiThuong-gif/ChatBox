-- Per-owner schema, based on schema version 10.

CREATE TABLE document_texts (
    processing_key TEXT PRIMARY KEY,
    content_sha256 TEXT NOT NULL,
    extracted_text TEXT NOT NULL,
    chunks_json TEXT NOT NULL
, pages_json TEXT, report_json TEXT, review_reason TEXT);

CREATE TABLE documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    storage_name TEXT NOT NULL UNIQUE,
    byte_size INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    processing_key TEXT NOT NULL REFERENCES document_texts(processing_key),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    sources_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
, read_documents_json TEXT NOT NULL DEFAULT '[]');

CREATE TABLE answer_cache (
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    cache_key TEXT NOT NULL,
    response_json TEXT NOT NULL,
    PRIMARY KEY (conversation_id, document_id, cache_key)
);

CREATE TABLE message_attachments (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    filename TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    PRIMARY KEY (message_id, position)
);

CREATE TABLE memory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('document', 'note')),
    source TEXT NOT NULL,
    conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
, processing_key TEXT REFERENCES document_texts(processing_key), review_reason TEXT, review_report_json TEXT);

CREATE TABLE memory_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL REFERENCES memory_items(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    page INTEGER,
    context TEXT NOT NULL,
    terms TEXT NOT NULL
, chunk_position INTEGER);

CREATE VIRTUAL TABLE memory_index USING fts5(terms, content='memory_chunks', content_rowid='id');

CREATE TABLE memory_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL
);

CREATE TABLE grounded_cache (
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    cache_key TEXT NOT NULL,
    response_json TEXT NOT NULL,
    PRIMARY KEY (conversation_id, cache_key)
);

CREATE TABLE memory_import_queue (
                    document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE
                );

CREATE TABLE "embedding_import" (
    model_version TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    vector BLOB NOT NULL CHECK (length(vector) = 4 * dimensions),
    PRIMARY KEY (model_version, input_hash)
);

CREATE TABLE memory_labels (
    memory_id INTEGER PRIMARY KEY REFERENCES memory_items(id) ON DELETE CASCADE,
    metadata_json TEXT NOT NULL CHECK (json_valid(metadata_json))
);

CREATE TABLE semantic_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generation INTEGER NOT NULL
);

CREATE TABLE embedding_links (
    chunk_id INTEGER PRIMARY KEY REFERENCES memory_chunks(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    processing_key TEXT,
    model_version TEXT NOT NULL,
    input_hash TEXT NOT NULL
);

CREATE TABLE memory_exports (
    memory_id INTEGER PRIMARY KEY REFERENCES memory_items(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL DEFAULT 1,
    exported_revision INTEGER,
    error TEXT
);

CREATE TABLE message_evidence (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    assessment_json TEXT NOT NULL
);

CREATE TABLE message_context (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK (mode IN ('normal', 'grounded')),
    intent TEXT,
    scale TEXT,
    memory_revision INTEGER,
    clarification TEXT
);

CREATE TABLE memory_export_retries (
    memory_id INTEGER PRIMARY KEY REFERENCES memory_exports(memory_id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    attempts INTEGER NOT NULL,
    retry_at REAL NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE rule_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL
);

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

CREATE INDEX messages_by_conversation ON messages(conversation_id, id);

CREATE INDEX messages_by_document ON messages(document_id);

CREATE INDEX conversations_by_document ON conversations(document_id);

CREATE INDEX documents_by_processing_key ON documents(processing_key);

CREATE INDEX document_texts_by_content_hash ON document_texts(content_sha256);

CREATE INDEX cache_by_document ON answer_cache(document_id);

CREATE INDEX chunks_by_memory ON memory_chunks(memory_id);

CREATE INDEX memory_by_processing_key ON memory_items(processing_key);

CREATE INDEX embedding_links_by_vector ON embedding_links(model_version, input_hash);

CREATE INDEX dynamic_rules_by_scope ON dynamic_rules(conversation_id, active);

CREATE INDEX semantic_answers_by_partition ON semantic_answer_cache(partition);

CREATE INDEX semantic_answers_by_age ON semantic_answer_cache(created_at);

CREATE TRIGGER memory_index_insert AFTER INSERT ON memory_chunks BEGIN
    INSERT INTO memory_index(rowid, terms) VALUES (new.id, new.terms);
END;

CREATE TRIGGER memory_index_delete AFTER DELETE ON memory_chunks BEGIN
    INSERT INTO memory_index(memory_index, rowid, terms) VALUES ('delete', old.id, old.terms);
END;

CREATE TRIGGER semantic_refresh AFTER UPDATE OF processing_key, review_reason ON memory_items
WHEN OLD.processing_key IS NOT NEW.processing_key OR OLD.review_reason IS NOT NEW.review_reason
BEGIN
    DELETE FROM embedding_links WHERE chunk_id IN (SELECT id FROM memory_chunks WHERE memory_id = NEW.id);
    DELETE FROM memory_labels WHERE memory_id = NEW.id;
END;

CREATE TRIGGER memory_export_insert AFTER INSERT ON memory_items BEGIN
    INSERT INTO memory_exports(memory_id) VALUES (NEW.id);
END;

CREATE TRIGGER memory_export_update AFTER UPDATE OF source, processing_key, review_reason, review_report_json ON memory_items BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id = NEW.id;
END;

CREATE TRIGGER memory_export_label_insert AFTER INSERT ON memory_labels BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id = NEW.memory_id;
END;

CREATE TRIGGER memory_export_label_delete AFTER DELETE ON memory_labels BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id = OLD.memory_id;
END;

CREATE TRIGGER memory_export_link_insert AFTER INSERT ON embedding_links BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL
        WHERE memory_id = (SELECT memory_id FROM memory_chunks WHERE id = NEW.chunk_id);
END;

CREATE TRIGGER memory_export_link_delete AFTER DELETE ON embedding_links BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL
        WHERE memory_id = (SELECT memory_id FROM memory_chunks WHERE id = OLD.chunk_id);
END;

CREATE TRIGGER memory_export_link_update AFTER UPDATE ON embedding_links
WHEN OLD.model_version <> NEW.model_version OR OLD.input_hash <> NEW.input_hash BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL
        WHERE memory_id = (SELECT memory_id FROM memory_chunks WHERE id = NEW.chunk_id);
END;

CREATE TRIGGER memory_export_document_insert AFTER INSERT ON documents BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id IN (
        SELECT id FROM memory_items WHERE substr(processing_key, instr(processing_key, ':') + 1)
                                        = substr(NEW.processing_key, instr(NEW.processing_key, ':') + 1)
    );
END;

CREATE TRIGGER memory_export_document_delete AFTER DELETE ON documents BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id IN (
        SELECT id FROM memory_items WHERE substr(processing_key, instr(processing_key, ':') + 1)
                                        = substr(OLD.processing_key, instr(OLD.processing_key, ':') + 1)
    );
END;

CREATE TRIGGER memory_export_document_update AFTER UPDATE ON documents BEGIN
    UPDATE memory_exports SET revision = revision + 1, error = NULL WHERE memory_id IN (
        SELECT id FROM memory_items WHERE substr(processing_key, instr(processing_key, ':') + 1) IN (
            substr(OLD.processing_key, instr(OLD.processing_key, ':') + 1),
            substr(NEW.processing_key, instr(NEW.processing_key, ':') + 1)
        )
    );
END;

CREATE TRIGGER dynamic_rules_insert AFTER INSERT ON dynamic_rules BEGIN
    UPDATE rule_state SET revision = revision + 1 WHERE id = 1;
END;

CREATE TRIGGER dynamic_rules_update AFTER UPDATE ON dynamic_rules BEGIN
    UPDATE rule_state SET revision = revision + 1 WHERE id = 1;
END;

CREATE TRIGGER dynamic_rules_delete AFTER DELETE ON dynamic_rules BEGIN
    UPDATE rule_state SET revision = revision + 1 WHERE id = 1;
END;

INSERT INTO memory_state VALUES (1, 0);
INSERT INTO semantic_state VALUES (1, 0);
INSERT INTO rule_state VALUES (1, 0);

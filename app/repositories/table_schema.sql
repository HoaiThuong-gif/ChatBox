CREATE TABLE IF NOT EXISTS document_tables (
    processing_key TEXT NOT NULL REFERENCES document_texts(processing_key) ON DELETE CASCADE,
    table_number INTEGER NOT NULL,
    page INTEGER,
    columns_json TEXT NOT NULL,
    rows_json TEXT NOT NULL,
    first_chunk INTEGER NOT NULL,
    PRIMARY KEY (processing_key, table_number)
);
CREATE TABLE IF NOT EXISTS message_blocks (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    blocks_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS table_scans (
    processing_key TEXT NOT NULL REFERENCES document_texts(processing_key) ON DELETE CASCADE,
    version TEXT NOT NULL,
    PRIMARY KEY (processing_key, version)
);
CREATE TABLE IF NOT EXISTS conversation_tables (
    conversation_id INTEGER PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    state_json TEXT NOT NULL CHECK(json_valid(state_json))
);

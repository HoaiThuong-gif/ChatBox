CREATE TABLE IF NOT EXISTS conversation_pins (
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    document_id INTEGER NOT NULL,
    PRIMARY KEY(conversation_id, position),
    UNIQUE(conversation_id, document_id)
);
CREATE TABLE IF NOT EXISTS turn_context (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    user_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    intent_kind TEXT NOT NULL,
    action TEXT NOT NULL,
    reference_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
    scope_json TEXT NOT NULL,
    rule_revision INTEGER NOT NULL
);

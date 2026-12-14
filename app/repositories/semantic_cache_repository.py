import json
import re

from app.models.chat import DocumentChatResponse
from app.repositories.chat_repository import ChatRepository
from app.repositories.memory_repository import ACTIVE_SOURCE, CHUNK_TEXT
from app.services.document_service import normalize_excerpt

TTL = 7 * 24 * 60 * 60


def citation_matches_live_chunk(text: str, excerpt: str, quote: str | None) -> bool:
    if text == excerpt:
        return True
    # Narrowed citations are produced by the output gate from verified quotes.
    # Validate every segment against the identified live chunk, without matching
    # inside words, fractional numbers, or comma-separated quantities.
    if not quote or excerpt != quote:
        return False
    chunk = normalize_excerpt(text)
    for segment in quote.split("\n\n"):
        normalized = normalize_excerpt(segment)
        if not normalized or not re.search(rf"(?<!\w)(?<!\d[.,]){re.escape(normalized)}(?!\w|[.,]\d)", chunk):
            return False
    return True


def sources_live(db, reply: DocumentChatResponse, *, require_chunks: bool = False) -> bool:
    if not reply.sources:
        return False
    for source in reply.sources:
        if source.memory_id is not None:
            item = db.execute(f"""SELECT i.processing_key FROM memory_items i
                LEFT JOIN document_texts d ON d.processing_key=i.processing_key WHERE i.id=?
                AND i.review_reason IS NULL AND d.review_reason IS NULL AND {ACTIVE_SOURCE}""",(source.memory_id,)).fetchone()
            if item is None or item["processing_key"] != source.processing_key:
                return False
        elif source.document_id is None or require_chunks:
            return False
        if source.document_id is not None:
            doc = db.execute("""SELECT f.revision,f.processing_key FROM documents f JOIN document_texts d
                ON d.processing_key=f.processing_key WHERE f.id=? AND d.review_reason IS NULL""",
                (source.document_id,)).fetchone()
            if doc is None or (doc["revision"],doc["processing_key"]) != (source.document_revision,source.processing_key):
                return False
        if source.chunk_id is not None:
            chunk = db.execute(f"""SELECT {CHUNK_TEXT} FROM memory_chunks c JOIN memory_items i ON i.id=c.memory_id
                LEFT JOIN document_texts d ON d.processing_key=i.processing_key WHERE c.id=? AND c.memory_id=?""",
                (source.chunk_id,source.memory_id)).fetchone()
            if chunk is None or not citation_matches_live_chunk(chunk[0], source.excerpt, source.quote):
                return False
        elif require_chunks:
            return False
    return True


class SemanticCacheRepository:
    def __init__(self, chat: ChatRepository) -> None:
        self.chat = chat

    def contains_partition(self, partition: str) -> bool:
        with self.chat.connect() as db:
            return db.execute("SELECT 1 FROM semantic_answer_cache WHERE partition=? AND created_at>=unixepoch()-? LIMIT 1",
                              (partition, TTL)).fetchone() is not None

    def get(self, partition: str, entry: str, canonical: str) -> DocumentChatResponse | None:
        with self.chat.connect() as db:
            row = db.execute("""SELECT response_json FROM semantic_answer_cache WHERE
                partition=? AND id=? AND canonical_question=? AND created_at>=unixepoch()-?""",
                (partition, entry, canonical, TTL)).fetchone()
            if row:
                reply = DocumentChatResponse.model_validate_json(row[0])
                if reply.answer_origin == "memory" and reply.evidence and reply.evidence.status == "sufficient":
                    return reply if sources_live(db, reply, require_chunks=True) else None
        return None

    def save(self, entry: str, partition: str, original: str, effective: str, canonical: str,
             deps: dict, reply: DocumentChatResponse) -> None:
        with self.chat.connect(write=True) as db:
            versions = db.execute("SELECT m.revision,r.revision,s.generation FROM memory_state m,rule_state r,semantic_state s").fetchone()
            if tuple(versions) != (deps["memory_revision"],deps["rule_revision"],deps["generation"]):
                return
            if sources_live(db, reply, require_chunks=True):
                db.execute("""INSERT OR REPLACE INTO semantic_answer_cache
                    (id,conversation_id,partition,original_question,effective_question,canonical_question,dependencies_json,response_json)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (entry,deps["conversation_id"],partition,original,effective,canonical,json.dumps(deps),reply.model_dump_json()))

    def sweep(self, version: str, generation_model: str | None) -> set[str]:
        with self.chat.connect(write=True) as db:
            db.execute("""DELETE FROM semantic_answer_cache WHERE created_at < unixepoch()-? OR
                json_extract(dependencies_json,'$.memory_revision') <> (SELECT revision FROM memory_state WHERE id=1) OR
                json_extract(dependencies_json,'$.rule_revision') <> (SELECT revision FROM rule_state WHERE id=1) OR
                json_extract(dependencies_json,'$.generation') <> (SELECT generation FROM semantic_state WHERE id=1) OR
                json_extract(dependencies_json,'$.embedding_model') <> ? OR
                (? IS NOT NULL AND json_extract(dependencies_json,'$.generation_model') <> ?)""",
                (TTL,version,generation_model,generation_model))
            return {row[0] for row in db.execute("SELECT id FROM semantic_answer_cache")}

    def remove(self, ids: set[str]) -> None:
        if ids:
            with self.chat.connect(write=True) as db:
                db.executemany("DELETE FROM semantic_answer_cache WHERE id=?", [(i,) for i in ids])

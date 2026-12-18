import json
import re

from app.models.chat import DocumentChatResponse
from app.repositories.chat_repository import ChatRepository
from app.repositories.memory_repository import ACTIVE_SOURCE, CHUNK_TEXT, CHUNK_PAGE_END, fts_terms
from app.services.document_service import normalize_excerpt
from app.services.developer_debug import TTL_SECONDS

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

    def lexical(self, partition: str, question: str, limit: int):
        query = fts_terms(re.findall(r"\w+", question.casefold()), "OR")
        if not query:
            return []
        with self.chat.connect() as db:
            return db.execute("""SELECT c.id,cache_questions.rank FROM cache_questions
                JOIN cache_profiles p ON p.id=cache_questions.rowid
                JOIN semantic_answer_cache c ON c.id=p.entry
                WHERE cache_questions MATCH ? AND c.partition=? AND c.created_at>=unixepoch()-?
                ORDER BY cache_questions.rank,c.id LIMIT ?""", (query, partition, TTL, limit)).fetchall()

    def candidates(self, key, entries):
        with self.chat.connect() as db:
            rows = db.execute("""SELECT c.id,c.effective_question,c.canonical_question,c.conversation_id,
                p.intent_json,p.rag_ms FROM semantic_answer_cache c JOIN cache_profiles p ON c.id=p.entry
                WHERE c.id IN (SELECT value FROM json_each(?)) AND c.partition=? AND c.created_at>=unixepoch()-?""",
                (json.dumps(entries), key, TTL))
            return {row["id"]: row for row in rows}

    def evidence_rows(self, reply):
        with self.chat.connect() as db:
            if not sources_live(db, reply, require_chunks=True):
                return []
            return [dict(row) for row in db.execute(f"""SELECT c.id AS chunk_id,i.processing_key,
                i.id AS memory_id,i.source,{CHUNK_TEXT} AS text,c.page,c.context,{CHUNK_PAGE_END} AS page_end,
                substr(d.extracted_text,1,1000) AS heading FROM memory_chunks c
                JOIN memory_items i ON i.id=c.memory_id LEFT JOIN document_texts d ON d.processing_key=i.processing_key
                WHERE c.id IN (SELECT value FROM json_each(?))""",
                (json.dumps([s.chunk_id for s in reply.sources]),))]

    def record(self, conversation, entry, decision, reason, lookup_ms, baseline, rag_ms, detail):
        with self.chat.connect(write=True) as db:
            if decision == "exact":
                row = db.execute("""SELECT rag_ms FROM cache_lookups WHERE cache_id=? AND rag_ms IS NOT NULL
                    AND created_at>=unixepoch()-? ORDER BY id DESC LIMIT 1""", (entry, TTL)).fetchone()
                baseline = row[0] if row else None
            saved = baseline - lookup_ms if baseline is not None and decision in ("semantic", "exact") else None
            db.execute("""INSERT INTO cache_lookups(conversation_id,cache_id,decision,reason,lookup_ms,
                saved_ms,rag_ms,detail_json) VALUES (?,?,?,?,?,?,?,?)""",
                (conversation,entry,decision,reason,lookup_ms,saved,rag_ms,detail))

    def save(self, entry: str, partition: str, original: str, effective: str, canonical: str,
             deps: dict, reply: DocumentChatResponse, slots: dict, rag_ms: float | None) -> None:
        with self.chat.connect(write=True) as db:
            versions = db.execute("SELECT m.revision,r.revision,s.generation FROM memory_state m,rule_state r,semantic_state s").fetchone()
            if tuple(versions) != (deps["memory_revision"],deps["rule_revision"],deps["generation"]):
                return
            if sources_live(db, reply, require_chunks=True):
                db.execute("""INSERT OR REPLACE INTO semantic_answer_cache
                    (id,conversation_id,partition,original_question,effective_question,canonical_question,dependencies_json,response_json)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (entry,deps["conversation_id"],partition,original,effective,canonical,json.dumps(deps),reply.model_dump_json()))
                profile = db.execute("INSERT INTO cache_profiles(entry,intent_json,rag_ms) VALUES (?,?,?)",
                                     (entry,json.dumps(slots),rag_ms))
                db.execute("INSERT INTO cache_questions(rowid,question) VALUES (?,?)", (profile.lastrowid,effective))

    def prune_logs(self):
        with self.chat.connect(write=True) as db:
            db.execute("DELETE FROM cache_lookups WHERE created_at<unixepoch()-?", (TTL,))
            db.execute("UPDATE cache_lookups SET detail_json=NULL WHERE detail_json IS NOT NULL AND created_at<unixepoch()-?",
                       (TTL_SECONDS,))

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

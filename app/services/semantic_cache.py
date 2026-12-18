import json
import logging
import os
import re
import sqlite3
import unicodedata
from hashlib import sha256
from threading import Event, Thread

from pydantic import ValidationError

from app.repositories.chroma_repository import ChromaRepository, VectorStoreError
from app.repositories.semantic_cache_repository import SemanticCacheRepository
from app.services.ollama_service import OLLAMA_MODEL
from app.services.semantic_search import (EmbeddingError, SemanticSearch, KEYWORD_WEIGHT,
                                          SEMANTIC_WEIGHT, RRF_CONSTANT)
from app.services.cache_intent import GREEN, YELLOW, TOP_K, intent, mismatch, ranked_candidates, supports
from app.services.developer_debug import bounded, enabled as debug_enabled, event

logger = logging.getLogger(__name__)
TEMPORARY = re.compile(r"\b(?:hiện tại|mới nhất|hôm nay|hôm qua|ngày mai|tuần này|năm nay|currently|latest|today|tomorrow|now)\b", re.I)
POLICY = 4
PARAPHRASES = (
    (r"\b(?:ở|nằm ở) tầng (?:mấy|bao nhiêu)\b", "ở tầng bao nhiêu"),
    (r"\b(?:mấy|bao nhiêu) (ngày|giờ|phút|tháng|tuần|máy|người|tín chỉ)\b", r"bao nhiêu \1"),
    (r"\b(?:có nghĩa là|nghĩa là|là) gì\b", "là gì"),
    (r"\b(cần bao nhiêu|cần mấy|cần từ mức nào)\b", "cần bao nhiêu"),
    (r"\b(?:tối thiểu|ít nhất)\b", "tối thiểu"),
    (r"\b(?:how many|what number of)\b", "how many"),
)


def canonical(question: str) -> str:
    text = unicodedata.normalize("NFC", " ".join(question.split())).rstrip(" ?.")
    identifiers = re.findall(r"\b[A-Z]+[A-Z0-9-]*\d[A-Z0-9-]*\b",text)
    text = text.casefold()
    text = re.sub(r"^(?:vui lòng |hãy |xin |please )?(?:cho tôi biết|cho biết|tell me)[: ,]+", "", text)
    for match, replacement in PARAPHRASES:
        text = re.sub(match, replacement, text)
    return text + ("\0" + " ".join(identifiers) if identifiers else "")


def cacheable(question: str) -> bool:
    return not TEMPORARY.search(question)


def partition(dependencies: dict) -> str:
    return sha256(json.dumps(dependencies, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def semantic_partition(deps: dict, slots: dict) -> str:
    if (deps.get("shareable") and deps.get("owner") and slots["complete"]
            and deps["routes"] == ["memory"] and not deps["attachments"]):
        return partition({**deps, "conversation_id": None})
    return partition(deps)


class CacheVectors(ChromaRepository):
    prefix = "chatbox-answer-cache-"


class SemanticCache:
    def __init__(self, semantic: SemanticSearch, *, vectors=None) -> None:
        self.semantic = semantic
        self.repository = SemanticCacheRepository(semantic.memory.chat)
        self.vectors = vectors or CacheVectors(semantic.memory.chat.database.parent / "chroma-cache")
        self.stop = Event()
        self.active = os.getenv("CHATBOX_HYBRID_CACHE", "active") == "active"

    def models(self) -> tuple[str | None, str | None]:
        try:
            tags = self.semantic.embedding.request("/tags", timeout=3).get("models", [])
            models = {m["name"]:m["digest"] for m in tags if isinstance(m,dict) and m.get("name") and m.get("digest")}
            name = self.semantic.embedding.model
            name = name if ":" in name else name + ":latest"
            return models.get(OLLAMA_MODEL), (f"input-1:{name}:{models[name]}" if name in models else None)
        except (EmbeddingError, ValueError, TypeError):
            return None, None

    def vector(self, question: str, version: str) -> tuple[str, list[float]] | None:
        try:
            if self.semantic.version == version:
                return version, self.semantic.embedding.embed([question])[0]
        except EmbeddingError:
            return None
        return None

    def lookup(self, question: str, deps: dict, version: str, trace: dict):
        slots = intent(question)
        key = semantic_partition(deps, slots)
        trace.update(reason="empty_partition", candidates=[], mode="active" if self.active else "shadow")
        try:
            if not self.repository.contains_partition(key):
                return None, None
        except sqlite3.DatabaseError:
            trace["reason"] = "partition_error"
            event("semantic_cache_lookup", status="failed", step="partition_check")
            return None, None
        query_vector = self.vector(question, version)
        if query_vector is None:
            trace["reason"] = "vector_unavailable"
            event("semantic_cache_lookup", status="aborted", reason="query_vector_unavailable")
            return None, None
        try:
            nearest = self.vectors.nearest(version,query_vector[1],TOP_K,partition=key)
            lexical = self.repository.lexical(key, question, TOP_K)
            ranked = ranked_candidates(lexical, nearest, KEYWORD_WEIGHT, SEMANTIC_WEIGHT, RRF_CONSTANT)
            trace.update(reason="no_candidates", candidates=ranked)
            entries = [entry for entry, _ in nearest[:8]] + [item["id"] for item in ranked]
            rows = self.repository.candidates(key, entries)
            for item in ranked:
                row = rows.get(item["id"])
                if row:
                    item["question"] = row["effective_question"]
                    item["cross_conversation"] = row["conversation_id"] != deps["conversation_id"]
            # Preserve the existing normalized match even if RRF pushes it out of the shortlist.
            normalized = canonical(question)
            for entry, _ in nearest[:8]:
                row = rows.get(entry)
                if row and row["conversation_id"] == deps["conversation_id"] and row["canonical_question"] == normalized:
                    if result := self.repository.get(key, entry, normalized):
                        trace.update(reason="canonical", matched=entry, baseline=row["rag_ms"])
                        return result, query_vector
            for item in ranked:
                entry = item["id"]
                row = rows.get(entry)
                if not row:
                    item["reason"] = "expired_or_missing"
                    continue
                reason = mismatch(slots, json.loads(row["intent_json"]))
                score = item.get("cosine")
                if reason:
                    item["reason"] = reason
                elif score is None or not YELLOW <= score <= 1.00001:
                    item["reason"] = "low_similarity" if score is not None else "missing_vector"
                else:
                    result = self.repository.get(key, entry, row["canonical_question"])
                    if not result:
                        item["reason"] = "stale_source"
                        continue
                    if score < GREEN or item["cross_conversation"]:
                        if not supports(slots, result):
                            item["reason"] = "evidence_only"
                            if self.active and "evidence_rows" not in trace:
                                trace["evidence_rows"] = self.repository.evidence_rows(result)
                            continue
                    item["reason"] = "green" if score >= GREEN else "verified_quote"
                    if not self.active:
                        trace.update(reason="shadow_hit", proposed=entry)
                        return None, query_vector
                    trace.update(reason=item["reason"], matched=entry, baseline=row["rag_ms"])
                    trace.pop("evidence_rows", None)
                    return result, query_vector
            if ranked:
                trace["reason"] = "evidence_only" if trace.get("evidence_rows") else ranked[0]["reason"]
        except (VectorStoreError, sqlite3.DatabaseError, ValidationError, ValueError, KeyError, TypeError):
            trace["reason"] = "lookup_error"
            logger.debug("Semantic cache lookup unavailable", exc_info=True)
        return None, query_vector

    def record(self, deps, question, exact_key, kind, trace, lookup_ms, rag_ms):
        detail = None
        reason = "exact" if kind == "exact" else trace.get("reason", "exact_miss")
        if debug_enabled():
            detail = json.dumps(bounded({"question": question, "intent": intent(question), **trace}))
        try:
            self.repository.record(deps["conversation_id"], trace.get("matched", exact_key),
                                   kind or "miss", reason, lookup_ms, trace.get("baseline"), rag_ms, detail)
        except sqlite3.DatabaseError:
            logger.debug("Cache metrics unavailable", exc_info=True)

    def remember(self, dependencies: dict, original: str, effective: str, reply, query_vector, rag_ms=None) -> None:
        version = dependencies["embedding_model"]
        query_vector = query_vector or self.vector(effective, version)
        if query_vector is None or query_vector[0] != version:
            return
        slots = intent(effective)
        key = semantic_partition(dependencies, slots)
        entry = sha256((partition(dependencies) + "\0" + effective).encode()).hexdigest()
        try:
            with self.vectors.lock:
                self.vectors.upsert_partition(version, entry, query_vector[1], key)
                self.repository.save(entry,key,original,effective,canonical(effective),dependencies,reply,slots,rag_ms)
        except (VectorStoreError, sqlite3.DatabaseError):
            logger.warning("Could not persist semantic cache entry", exc_info=True)

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.repository.prune_logs()
            except sqlite3.DatabaseError:
                logger.debug("Cache log cleanup deferred", exc_info=True)
            version = self.semantic.version
            if version:
                try:
                    generator, _ = self.models()
                    with self.vectors.lock:
                        active = self.repository.sweep(version, generator)
                        if active or self.vectors.path.is_dir():
                            self.vectors.prepare(version)
                            self.vectors.prune(version, active)
                            ids = sorted(active)
                            for pos in range(0,len(ids),256):
                                batch = set(ids[pos:pos + 256])
                                self.repository.remove(batch - self.vectors.existing(version, batch))
                except (VectorStoreError, sqlite3.DatabaseError):
                    logger.debug("Semantic cache maintenance deferred", exc_info=True)
            self.stop.wait(30)

    def start(self) -> Thread:
        worker = Thread(target=self.run, name="chatbox-semantic-cache", daemon=True)
        worker.start()
        return worker

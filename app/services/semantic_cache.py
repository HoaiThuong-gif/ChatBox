import json
import logging
import re
import sqlite3
import unicodedata
from hashlib import sha256
from threading import Event, Thread

from pydantic import ValidationError

from app.repositories.chroma_repository import ChromaRepository, VectorStoreError
from app.repositories.semantic_cache_repository import SemanticCacheRepository
from app.services.ollama_service import OLLAMA_MODEL
from app.services.semantic_search import EmbeddingError, SemanticSearch
from app.services.developer_debug import event

logger = logging.getLogger(__name__)
TEMPORARY = re.compile(r"\b(?:hiện tại|mới nhất|hôm nay|hôm qua|ngày mai|tuần này|năm nay|currently|latest|today|tomorrow|now)\b", re.I)
POLICY = 1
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


class CacheVectors(ChromaRepository):
    prefix = "chatbox-answer-cache-"


class SemanticCache:
    def __init__(self, semantic: SemanticSearch, *, vectors=None) -> None:
        self.semantic = semantic
        self.repository = SemanticCacheRepository(semantic.memory.chat)
        self.vectors = vectors or CacheVectors(semantic.memory.chat.database.parent / "chroma-cache")
        self.stop = Event()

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

    def lookup(self, question: str, key: str, version: str):
        try:
            if not self.repository.contains_partition(key):
                return None, None
        except sqlite3.DatabaseError:
            event("semantic_cache_lookup", status="failed", step="partition_check")
            return None, None
        query_vector = self.vector(question, version)
        if query_vector is None:
            event("semantic_cache_lookup", status="aborted", reason="query_vector_unavailable")
            return None, None
        try:
            for candidate, _ in self.vectors.nearest(version,query_vector[1],8,partition=key):
                if result := self.repository.get(key,candidate,canonical(question)):
                    return result, query_vector
        except (VectorStoreError, sqlite3.DatabaseError, ValidationError):
            logger.debug("Semantic cache lookup unavailable", exc_info=True)
        return None, query_vector

    def remember(self, dependencies: dict, original: str, effective: str, reply, query_vector) -> None:
        version = dependencies["embedding_model"]
        query_vector = query_vector or self.vector(effective, version)
        if query_vector is None or query_vector[0] != version:
            return
        key = partition(dependencies)
        entry = sha256((key + "\0" + effective).encode()).hexdigest()
        try:
            with self.vectors.lock:
                self.vectors.upsert_partition(version, entry, query_vector[1], key)
                self.repository.save(entry,key,original,effective,canonical(effective),dependencies,reply)
        except (VectorStoreError, sqlite3.DatabaseError):
            logger.warning("Could not persist semantic cache entry", exc_info=True)

    def run(self) -> None:
        while not self.stop.is_set():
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

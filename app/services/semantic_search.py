import json
import logging
import math
import os
import sqlite3
from threading import Event, Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.repositories.chat_repository import ChatRepository
from app.repositories.chroma_repository import VectorStoreError
from app.repositories.memory_repository import MemoryRepository
from app.repositories.semantic_repository import SemanticRepository, embedding_input, input_hash
from app.services.document_service import search_terms
from app.services.document_outline import outline_request
from app.services.knowledge_taxonomy import TAXONOMY_VERSION, classify_query
from app.services.ollama_service import OllamaError, OllamaService
from app.services.scoped_scores import scope_for_source, score_scopes, score_value
from app.services.developer_debug import enabled as debug_enabled, event

logger = logging.getLogger(__name__)
MODEL = "bge-m3"
OLLAMA_URL = "http://127.0.0.1:11434/api"
BATCH_SIZE = 16


class EmbeddingError(Exception):
    pass


class OllamaEmbedding:
    def __init__(self, model: str, endpoint: str = OLLAMA_URL) -> None:
        self.model = model
        self.endpoint = endpoint

    def request(self, path: str, payload: dict | None = None, *, timeout: int) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        request = Request(self.endpoint + path, data=body, headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=timeout) as response:
                data = json.load(response)
        except HTTPError as error:
            error.close()
            raise EmbeddingError("Ollama không xử lý được yêu cầu embedding.") from error
        except (OSError, ValueError) as error:
            raise EmbeddingError("Không kết nối được dịch vụ embedding Ollama.") from error
        if not isinstance(data, dict):
            raise EmbeddingError("Ollama trả dữ liệu embedding sai định dạng.")
        return data

    def version(self) -> str:
        models = self.request("/tags", timeout=3).get("models", [])
        name = self.model if ":" in self.model else self.model + ":latest"
        if not isinstance(models, list):
            raise EmbeddingError("Ollama trả danh sách mô hình sai định dạng.")
        for item in models:
            if isinstance(item, dict) and item.get("name") == name and item.get("digest"):
                return f"input-1:{name}:{item['digest']}"
        raise EmbeddingError(f"Chưa có mô hình embedding. Chạy ollama pull {self.model}.")

    def embed(self, texts: list[str], *, timeout: int = 12) -> list[list[float]]:
        result = self.request("/embed", {"model": self.model, "input": texts, "truncate": False,
                                         "keep_alive": "90s"}, timeout=timeout)
        vectors = result.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise EmbeddingError("Ollama trả embedding sai định dạng.")
        output = []
        for vector in vectors:
            if (not isinstance(vector, list) or not 1 <= len(vector) <= 4096
                or not all(isinstance(item, (float, int)) and math.isfinite(item) for item in vector)):
                raise EmbeddingError("Vector embedding không hợp lệ.")
            if self.model.split(":", 1)[0] == MODEL and len(vector) != 1024:
                raise EmbeddingError("Vector BGE-M3 phải có 1.024 chiều.")
            norm = math.sqrt(sum(item * item for item in vector))
            if not math.isfinite(norm) or norm <= 0:
                raise EmbeddingError("Vector embedding không có độ lớn hợp lệ.")
            if output and len(output[0]) != len(vector):
                raise EmbeddingError("Kích thước vector embedding không nhất quán.")
            output.append([item / norm for item in vector])
        return output


def fuse(lexical: list[dict], semantic: list[dict], terms: set[str]) -> list[dict]:
    if not semantic:
        return lexical
    scores: dict[int, float] = {}
    candidates = {}
    # FTS còn tìm cả tên tệp và tiêu đề; hạ ưu tiên khi văn bản đoạn chỉ khớp một từ rời.
    lexical_hits = [row for row in lexical[:40] if len(terms & search_terms(row["text"])) >= min(2, len(terms))]
    best = semantic[0]["similarity"]
    nearest = [row for row in semantic if row["similarity"] >= best - 0.12]
    for weight, rows in ((1.0, lexical_hits), (1.35, nearest)):
        for position, row in enumerate(rows, 1):
            chunk_id = row["chunk_id"]
            candidates.setdefault(chunk_id, {}).update(row)
            candidates[chunk_id]["lexical_rank" if weight == 1.0 else "semantic_rank"] = position
            scores[chunk_id] = scores.get(chunk_id, 0.0) + weight / (20 + position)
    for chunk_id, row in candidates.items():
        if row.get("metadata_json"):
            labels = json.loads(row["metadata_json"])
            text = " ".join([labels.get("domain") or "", *labels.get("topics", []), *labels.get("keywords", [])])
            scores[chunk_id] += min(len(terms & search_terms(text)), 3) * 0.001
        row["rrf"] = scores[chunk_id]
    ranked = [candidates[chunk_id] for chunk_id in sorted(scores, key=lambda key: (-scores[key], key))]
    included = set(candidates)
    # Các luật kiểm chứng số liệu vẫn được đối chiếu với danh sách FTS đầy đủ.
    return ranked + [row for row in lexical if row["chunk_id"] not in included]


def prioritize_evidence(question: str, ranked: list[dict], lexical: list[dict]) -> list[dict]:
    scopes = score_scopes(question)
    first = []
    if scopes:
        # Đưa đoạn thật sự nêu ngưỡng của từng phạm vi lên trước các đoạn cùng chủ đề.
        verified = {scope: [] for scope in scopes}
        for row in ranked:
            scope = scope_for_source(row)
            if scope in verified and score_value(row["text"], question) is not None:
                verified[scope].append(row)
        first = [rows[0] for rows in verified.values() if rows]
    elif outline_request(question):
        # Yêu cầu đọc đề mục thường nêu tên hoặc số hiệu nguồn. Giữ các kết quả tìm theo số hiệu.
        first = lexical[:8]
    preferred = {row["chunk_id"] for row in first}
    return first + [row for row in ranked if row["chunk_id"] not in preferred]


class SemanticSearch:
    def __init__(self, repo: ChatRepository, embedding: OllamaEmbedding | None = None, *, vectors=None) -> None:
        self.repository = SemanticRepository(repo, vectors)
        self.memory = MemoryRepository(repo)
        self.embedding = embedding or OllamaEmbedding(os.environ.get("CHATBOX_EMBEDDING_MODEL", MODEL))
        self.version: str | None = None
        self.error: str | None = "Đang kiểm tra mô hình embedding."
        self.label_error: str | None = None
        self.indexing = False
        self.stop = Event()
        self.needs_reconcile = Event()
        self.last_reconcile = 0.0
        self.last_cleanup: tuple[str, int, int] | None = None

    def refresh(self) -> None:
        try:
            version = self.embedding.version()
            if version != self.version or self.needs_reconcile.is_set() or monotonic() - self.last_reconcile >= 60:
                self.needs_reconcile.clear()
                self.repository.reconcile(version)
                self.last_reconcile = monotonic()
                self.last_cleanup = None
            self.version = version
            self.error = None
        except (EmbeddingError, VectorStoreError) as error:
            self.version, self.error = None, str(error)
        except sqlite3.DatabaseError:
            self.version, self.error = None, "Kho chỉ mục ngữ nghĩa tạm thời không khả dụng."
            logger.exception("Could not reconcile the semantic index")

    def index_batch(self) -> bool:
        version = self.version
        if version is None:
            return False
        rows = self.repository.pending(version, BATCH_SIZE)
        if not rows:
            return False
        inputs = {input_hash(row): embedding_input(row) for row in rows}
        known = self.repository.reusable(version, set(inputs))
        imported = self.repository.import_vectors(version, set(inputs) - known)
        pending = {digest: value for digest, value in inputs.items() if digest not in known and digest not in imported}
        vectors = self.embedding.embed(list(pending.values()), timeout=45) if pending else []
        if not self.stop.is_set() and self.version == version and (not pending or self.embedding.version() == version):
            self.repository.save_batch(version, rows, {**imported, **dict(zip(pending, vectors, strict=True))})
        elif pending:
            self.refresh()
        return True

    def start(self) -> tuple[Thread, Thread]:
        index = Thread(target=self.run, name="chatbox-index", daemon=True)
        labels = Thread(target=self.label_documents, name="chatbox-labels", daemon=True)
        index.start()
        labels.start()
        return index, labels

    def run(self) -> None:
        while not self.stop.is_set():
            self.refresh()
            try:
                self.indexing = True
                while not self.stop.is_set() and self.index_batch():
                    pass
                if self.version and not self.stop.is_set():
                    current = (self.version, self.memory.current_revision(), self.snapshot()[0])
                    if current != self.last_cleanup:
                        self.repository.remove_unused_vectors(self.version)
                        self.last_cleanup = current
            except (EmbeddingError, VectorStoreError, sqlite3.DatabaseError) as error:
                self.error = str(error) if isinstance(error, (EmbeddingError, VectorStoreError)) else "Không ghi được chỉ mục ngữ nghĩa."
                if not isinstance(error, EmbeddingError):
                    self.needs_reconcile.set()
                logger.warning("Semantic indexing paused: %s", error)
            finally:
                self.indexing = False
            self.stop.wait(5)

    def label_documents(self) -> None:
        ollama = OllamaService()
        while not self.stop.is_set():
            try:
                if document := self.repository.next_label():
                    metadata = ollama.classify_document(document["source"], document["extracted_text"])
                    if not self.stop.is_set():
                        self.repository.save_label(document, metadata)
                    self.label_error = None
                    continue
            except (OllamaError, sqlite3.DatabaseError) as error:
                self.label_error = "Chưa phân loại được tài liệu. Ứng dụng sẽ thử lại."
                logger.warning("Automatic document labels paused: %s", error)
            self.stop.wait(5)

    def snapshot(self) -> tuple[int, dict]:
        try:
            return self.repository.summary(self.version)
        except sqlite3.DatabaseError:
            self.error = "Kho chỉ mục ngữ nghĩa tạm thời không khả dụng."
            return 0, {}

    def status(self, snapshot: tuple[int, dict] | None = None) -> dict:
        generation, counts = snapshot if snapshot is not None else self.snapshot()
        indexed = sum(item["indexed"] for item in counts.values())
        total = sum(item["total"] for item in counts.values())
        if self.version and indexed and not self.error:
            try:
                self.repository.check_available(self.version)
            except (VectorStoreError, sqlite3.DatabaseError) as error:
                self.error = str(error) if isinstance(error, VectorStoreError) else "Không kiểm tra được chỉ mục ChromaDB."
                self.needs_reconcile.set()
        mode = "keyword" if self.error or not indexed else "partial" if indexed < total else "hybrid"
        reason = self.error
        if not reason and mode != "hybrid":
            reason = "Chỉ mục ngữ nghĩa đang được cập nhật." if total else "Memory chưa có đoạn đã lập chỉ mục."
        return {"mode": mode, "reason": reason, "indexed_chunks": indexed, "total_chunks": total,
                "model_version": self.version, "generation": generation, "vector_store": "chroma"}

    def item_status(self, item: dict, counts: dict) -> dict:
        state = counts.get(item["id"], {})
        indexed, total = state.get("indexed", 0), state.get("total", item.get("chunk_count", 0))
        if item["status"] == "needs_review":
            label = "needs_review"
        elif self.error:
            label = "unavailable"
        elif total and indexed == total:
            label = "ready"
        elif self.indexing:
            label = "indexing"
        else:
            label = "pending"
        return dict(item, metadata=item.get("metadata", state.get("metadata")), index_status=label,
                    indexed_chunks=indexed, total_chunks=total, index_error=self.error if label == "unavailable" else None,
                    classification_error=self.label_error if state.get("metadata") is None else None,
                    vector_store="chroma")

    def recall(self, question: str, terms: set[str],
               processing_keys: set[str] | None = None, *, query_vectors=None) -> tuple[list[dict], dict]:
        query_domains = classify_query(question)
        lexical = self.memory.recall(terms, processing_keys)[1]
        generation, counts = self.snapshot()
        if processing_keys is not None:
            counts = {item_id: values for item_id, values in counts.items() if values["processing_key"] in processing_keys}
        status = self.status((generation, counts))
        version = status["model_version"]
        if debug_enabled():
            event("domain_classification", taxonomy_version=TAXONOMY_VERSION, requirement=question,
                  domains=query_domains, scope="selected" if processing_keys is not None else "owner",
                  strategy="existing_hybrid", fallback=False, reason="domain_narrowing_not_enabled")
            event("keyword", count=len(lexical), candidates=[
                {key: row[key] for key in ("chunk_id", "memory_id", "processing_key", "bm25") if key in row}
                for row in lexical[:12]
            ], terms=sorted(terms), index_mode=status["mode"])
        if status["mode"] == "keyword" or version is None:
            event("semantic", status="skipped", reason=status["reason"])
            return lexical, status
        try:
            vector = query_vectors.get((version, question)) if query_vectors is not None else None
            if vector is None:
                vector = self.embedding.embed([question])[0]
                if query_vectors is not None:
                    query_vectors[version, question] = vector
            if self.version != version or self.embedding.version() != version:
                event("semantic", status="aborted", reason="model_version_changed")
                return lexical, dict(status, mode="keyword", reason="Phiên bản mô hình vừa thay đổi.")
            nearest = self.repository.neighbors(version, vector, 24, processing_keys)
        except (EmbeddingError, VectorStoreError, sqlite3.DatabaseError, ValueError, TypeError) as error:
            reason = str(error) if isinstance(error, (EmbeddingError, VectorStoreError)) else "Không đọc được chỉ mục ngữ nghĩa."
            if not isinstance(error, EmbeddingError):
                self.error = reason
                self.needs_reconcile.set()
            event("semantic", status="failed", error=type(error).__name__, reason=reason)
            return lexical, dict(status, mode="keyword", reason=reason)
        ranked = prioritize_evidence(question, fuse(lexical, nearest, terms), lexical)
        if debug_enabled():
            matches = []
            for row in ranked[:12]:
                labels = json.loads(row.get("metadata_json") or "null") or {}
                domain_ids = [domain["id"] for domain in labels.get("domains", [])]
                matches.append({"chunk_id": row["chunk_id"], "domains": domain_ids,
                                "domain_match": bool((set(query_domains) - {"unknown"}) & set(domain_ids))})
            event("domain_candidates", before=len(ranked), after=len(ranked), candidates=matches)
            event("semantic", status="completed", count=len(nearest), model=version, candidates=[
                {key: row[key] for key in ("chunk_id", "memory_id", "processing_key", "similarity") if key in row}
                for row in nearest[:12]
            ])
            event("hybrid", count=len(ranked), candidates=[
                {key: row[key] for key in ("chunk_id", "lexical_rank", "semantic_rank", "rrf") if key in row}
                for row in ranked[:12]
            ])
        return ranked, status

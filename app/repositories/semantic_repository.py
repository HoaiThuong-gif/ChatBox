import json
import math
import struct
from hashlib import sha256

from app.repositories.chat_repository import ChatRepository
from app.repositories.chroma_repository import ChromaRepository, VectorStoreError
from app.repositories.memory_repository import ACTIVE_SOURCE, CHUNK_PAGE_END, CHUNK_TEXT
from app.services.developer_debug import enabled as debug_enabled, evidence

MIN_SIMILARITY = 0.40

CHUNKS = f"""SELECT c.id AS chunk_id, i.id AS memory_id, i.fingerprint, i.processing_key,
    i.source, c.context, c.page, {CHUNK_PAGE_END} AS page_end, {CHUNK_TEXT} AS text,
    substr(d.extracted_text, 1, 1000) AS heading, m.metadata_json
    FROM memory_chunks c JOIN memory_items i ON i.id = c.memory_id
    LEFT JOIN document_texts d ON d.processing_key = i.processing_key
    LEFT JOIN memory_labels m ON m.memory_id = i.id"""
TRUSTED = f"i.review_reason IS NULL AND d.review_reason IS NULL AND {ACTIVE_SOURCE}"
VALID_LINK = "l.fingerprint = i.fingerprint AND l.processing_key IS i.processing_key"


def embedding_input(row) -> str:
    # Giữ chữ có dấu và ngữ cảnh. Giới hạn đoạn có ô bảng dài trước khi gọi Ollama.
    return "\n".join((row["source"][:255], row["context"][:750], row["text"][:4000]))


def input_hash(row) -> str:
    return sha256(embedding_input(row).encode("utf-8")).hexdigest()


class SemanticRepository:
    def __init__(self, chat: ChatRepository, vectors: ChromaRepository | None = None) -> None:
        self.chat = chat
        self.vectors = vectors or ChromaRepository(chat.database.parent / "chroma")

    def summary(self, model_version: str | None) -> tuple[int, dict]:
        with self.chat.connect() as db:
            generation = db.execute("SELECT generation FROM semantic_state WHERE id = 1").fetchone()[0]
            rows = db.execute(f"""SELECT i.id, i.processing_key, count(c.id) AS total,
                      count(l.chunk_id) AS indexed,
                      m.metadata_json
                FROM memory_items i
                LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                LEFT JOIN memory_labels m ON m.memory_id = i.id
                LEFT JOIN memory_chunks c ON c.memory_id = i.id AND {TRUSTED} AND length(trim({CHUNK_TEXT})) > 0
                LEFT JOIN embedding_links l ON l.chunk_id = c.id AND l.model_version = ? AND {VALID_LINK}
                GROUP BY i.id""", (model_version,))
            return generation, {row["id"]: dict(total=row["total"], indexed=row["indexed"], processing_key=row["processing_key"],
                                                metadata=json.loads(row["metadata_json"] or "null")) for row in rows}

    def pending(self, model_version: str, limit: int) -> list[dict]:
        with self.chat.connect() as db:
            return [dict(row) for row in db.execute(f"""{CHUNKS}
                LEFT JOIN embedding_links l ON l.chunk_id = c.id AND l.model_version = ? AND {VALID_LINK}
                WHERE {TRUSTED} AND length(trim({CHUNK_TEXT})) > 0 AND l.chunk_id IS NULL
                ORDER BY c.id LIMIT ?""", (model_version, limit))]

    def reusable(self, model_version: str, hashes: set[str]) -> set[str]:
        return self.vectors.existing(model_version, hashes)

    def import_vectors(self, model_version: str, hashes: set[str]) -> dict[str, list[float]]:
        if not hashes or getattr(self.chat, "user_id", None) is not None:
            return {}
        with self.chat.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'embedding_import'").fetchone():
                return {}
            rows = db.execute("""SELECT input_hash, dimensions, vector FROM embedding_import
                WHERE model_version = ? AND input_hash IN (SELECT value FROM json_each(?))""",
                (model_version, json.dumps(sorted(hashes))))
            vectors = {}
            for digest, size, blob in rows:
                if model_version.startswith("input-1:bge-m3:") and size != 1024:
                    continue
                if 0 < size <= 4096 and len(blob) == 4 * size:
                    vector = struct.unpack(f"<{size}f", blob)
                    if all(math.isfinite(value) for value in vector) and any(vector):
                        vectors[digest] = list(vector)
            return vectors

    def save_batch(self, model_version: str, rows: list[dict], vectors: dict[str, list[float]]) -> None:
        # Mỗi lần ghi là idempotent. SQLite chỉ công bố link khi ChromaDB xác nhận vector.
        with self.vectors.lock, self.chat.connect(write=True) as db:
            current_rows = []
            for row in rows:
                current = db.execute(f"{CHUNKS} WHERE {TRUSTED} AND c.id = ?", (row["chunk_id"],)).fetchone()
                if (current is not None and current["fingerprint"] == row["fingerprint"]
                    and current["processing_key"] == row["processing_key"] and input_hash(current) == input_hash(row)):
                    current_rows.append(row)
            hashes = {input_hash(row) for row in current_rows}
            self.vectors.upsert(model_version, {key: vector for key, vector in vectors.items() if key in hashes})
            if hashes - self.reusable(model_version, hashes):
                raise VectorStoreError("ChromaDB chưa xác nhận đủ vector của lô lập chỉ mục.")
            self.commit_links(db, model_version, current_rows)

    def commit_links(self, db, model_version: str, rows: list[dict]) -> None:
        changed = False
        for row in rows:
            changed |= bool(db.execute("""INSERT INTO embedding_links VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(chunk_id) DO UPDATE SET fingerprint=excluded.fingerprint,
                    processing_key=excluded.processing_key, model_version=excluded.model_version,
                    input_hash=excluded.input_hash WHERE embedding_links.model_version <> excluded.model_version
                        OR embedding_links.input_hash <> excluded.input_hash
                        OR embedding_links.fingerprint <> excluded.fingerprint
                        OR embedding_links.processing_key IS NOT excluded.processing_key""",
                    (row["chunk_id"], row["fingerprint"], row["processing_key"], model_version, input_hash(row))).rowcount)
        if changed:
            self.advance(db)

    def neighbors(self, model_version: str, vector: list[float], limit: int,
                  processing_keys: set[str] | None = None) -> list[dict]:
        scope = None if processing_keys is None else json.dumps(sorted(processing_keys))
        with self.vectors.lock:
            scoped_hashes = sorted(self.linked_hashes(model_version, scope))
            if scoped_hashes == []:
                return []
            total = len(scoped_hashes)
            count = min(limit, total)
            while count:
                distances = {} if debug_enabled() else None
                options = {"distances": distances} if distances is not None else {}
                scores = {digest: score for digest, score in self.vectors.nearest(
                    model_version, vector, count, scoped_hashes, **options
                ) if math.isfinite(score) and score >= MIN_SIMILARITY}
                with self.chat.connect() as db:
                    # ChromaDB chỉ gửi ID và điểm. Dữ liệu dùng làm nguồn luôn được lấy từ SQLite.
                    rows = db.execute(f"""{CHUNKS.replace('SELECT ', 'SELECT l.input_hash, ', 1)}
                        JOIN embedding_links l ON l.chunk_id = c.id AND {VALID_LINK}
                        WHERE {TRUSTED} AND l.model_version = ?
                        AND l.input_hash IN (SELECT value FROM json_each(?))
                        AND (? IS NULL OR i.processing_key IN (SELECT value FROM json_each(?)))""",
                        (model_version, json.dumps(list(scores)), scope, scope))
                    ranked = [dict(row, similarity=scores[row["input_hash"]]) for row in rows
                              if input_hash(row) == row["input_hash"]]
                    if distances:
                        inspected = db.execute(f"""{CHUNKS.replace('SELECT ', 'SELECT l.input_hash, ', 1)}
                            JOIN embedding_links l ON l.chunk_id = c.id AND {VALID_LINK}
                            WHERE {TRUSTED} AND l.model_version = ?
                            AND l.input_hash IN (SELECT value FROM json_each(?))
                            AND (? IS NULL OR i.processing_key IN (SELECT value FROM json_each(?)))""",
                            (model_version, json.dumps(list(distances)), scope, scope))
                        evidence("vector_query", requested=count, candidates=[
                            {"chunk_id": row["chunk_id"], "memory_id": row["memory_id"],
                             "filename": row["source"], "processing_key": row["processing_key"],
                             "vector_rank": distances[row["input_hash"]][0],
                             "distance": distances[row["input_hash"]][1],
                             "similarity": 1.0 - distances[row["input_hash"]][1],
                             "reason": ("similarity_threshold" if math.isfinite(distances[row["input_hash"]][1])
                                        else "invalid_vector_distance") if row["input_hash"] not in scores else None}
                            for row in inspected if row["input_hash"] in distances
                        ])
                if len(ranked) >= limit or len(scores) < count or count >= total:
                    ordered = sorted(ranked, key=lambda row: (row["similarity"], row["chunk_id"]), reverse=True)
                    if len(ordered) > limit:
                        evidence("semantic_limit", candidates=[
                            {"chunk_id": row["chunk_id"], "reason": "semantic_top_k"} for row in ordered[limit:]
                        ])
                    return ordered[:limit]
                count = min(count * 2, total)
            return []

    def linked_hashes(self, model_version: str, scope: str | None = None) -> set[str]:
        with self.chat.connect() as db:
            rows = db.execute(f"""SELECT DISTINCT l.input_hash FROM embedding_links l
                JOIN memory_chunks c ON c.id=l.chunk_id JOIN memory_items i ON i.id=c.memory_id
                LEFT JOIN document_texts d ON d.processing_key=i.processing_key
                WHERE l.model_version=? AND {VALID_LINK} AND {TRUSTED}
                AND (? IS NULL OR i.processing_key IN (SELECT value FROM json_each(?)))""",
                (model_version, scope, scope))
            return {row[0] for row in rows}

    def reconcile(self, model_version: str) -> None:
        with self.vectors.lock:
            self.vectors.prepare(model_version)
            with self.chat.connect() as db:
                rows = db.execute(f"""{CHUNKS.replace('SELECT ', 'SELECT l.input_hash, ', 1)}
                    JOIN embedding_links l ON l.chunk_id = c.id AND {VALID_LINK}
                    WHERE l.model_version = ? AND {TRUSTED}""", (model_version,))
                stale_chunks = [row["chunk_id"] for row in rows if not row["text"] or input_hash(row) != row["input_hash"]]
            hashes = sorted(self.linked_hashes(model_version))
            missing = set()
            for offset in range(0, len(hashes), 512):
                batch = set(hashes[offset:offset + 512])
                missing.update(batch - self.reusable(model_version, batch))
            with self.chat.connect(write=True) as db:
                changed = db.execute(f"""DELETE FROM embedding_links
                    WHERE model_version <> ? OR input_hash IN (SELECT value FROM json_each(?))
                    OR chunk_id IN (SELECT value FROM json_each(?))
                    OR NOT EXISTS (
                        SELECT 1 FROM memory_chunks c JOIN memory_items i ON i.id = c.memory_id
                        LEFT JOIN document_texts d ON d.processing_key = i.processing_key
                        WHERE c.id = embedding_links.chunk_id AND {TRUSTED}
                        AND embedding_links.fingerprint = i.fingerprint AND embedding_links.processing_key IS i.processing_key
                    )""", (model_version, json.dumps(sorted(missing)), json.dumps(stale_chunks))).rowcount
                if changed:
                    self.advance(db)

    def check_available(self, model_version: str) -> None:
        with self.chat.connect() as db:
            indexed = db.execute("SELECT count(DISTINCT input_hash) FROM embedding_links WHERE model_version = ?",
                                 (model_version,)).fetchone()[0]
        if self.vectors.count(model_version) < indexed:
            raise VectorStoreError("Chỉ mục ChromaDB thiếu vector đã xác nhận. Đang chờ đồng bộ lại.")

    def next_label(self) -> dict | None:
        with self.chat.connect() as db:
            row = db.execute(f"""SELECT i.id, i.processing_key, i.source, d.extracted_text
                FROM memory_items i JOIN document_texts d ON d.processing_key = i.processing_key
                LEFT JOIN memory_labels m ON m.memory_id = i.id
                WHERE i.kind = 'document' AND {TRUSTED} AND m.memory_id IS NULL ORDER BY i.id LIMIT 1""").fetchone()
            return dict(row) if row else None

    def remove_unused_vectors(self, model_version: str) -> None:
        with self.vectors.lock:
            with self.chat.connect() as db:
                active = {row[0] for row in db.execute(
                    "SELECT DISTINCT input_hash FROM embedding_links WHERE model_version = ?", (model_version,),
                )}
            self.check_available(model_version)
            self.vectors.prune(model_version, active)
            # Bỏ vùng chuyển tiếp sau khi toàn bộ link hợp lệ đã được ghi sang ChromaDB.
            if getattr(self.chat, "user_id", None) is None:
                with self.chat.connect(write=True) as db:
                    db.execute("DROP TABLE IF EXISTS embedding_import")

    def save_label(self, document: dict, metadata: dict) -> None:
        with self.chat.connect(write=True) as db:
            result = db.execute(f"""INSERT OR IGNORE INTO memory_labels
                SELECT i.id, ? FROM memory_items i JOIN document_texts d ON d.processing_key = i.processing_key
                WHERE i.id = ? AND i.processing_key = ? AND d.extracted_text = ? AND {TRUSTED}""",
                (json.dumps(metadata, ensure_ascii=False), document["id"], document["processing_key"],
                 document["extracted_text"]))
            if result.rowcount:
                self.advance(db)

    @staticmethod
    def advance(db) -> None:
        db.execute("UPDATE semantic_state SET generation = generation + 1 WHERE id = 1")
        db.execute("DELETE FROM grounded_cache")

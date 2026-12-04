import os
from hashlib import sha256
from pathlib import Path
from threading import RLock


class VectorStoreError(Exception):
    pass


class ChromaRepository:
    prefix = "chatbox-embedding-"

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = RLock()
        self._client = None
        self._directory_lock = None

    def _collection_name(self, model_version: str) -> str:
        return self.prefix + sha256(model_version.encode("utf-8")).hexdigest()[:40]

    def _get_client(self):
        if self._client is None:
            import chromadb
            from chromadb.config import Settings

            self.path.mkdir(parents=True, exist_ok=True)
            directory_lock = (self.path / "chatbox.lock").open("a+b")
            try:
                directory_lock.seek(0)
                if os.name == "nt":
                    from msvcrt import LK_NBLCK, locking

                    locking(directory_lock.fileno(), LK_NBLCK, 1)
                else:
                    from fcntl import LOCK_EX, LOCK_NB, flock

                    flock(directory_lock, LOCK_EX | LOCK_NB)
                self._client = chromadb.PersistentClient(
                    path=str(self.path), settings=Settings(anonymized_telemetry=False),
                )
            except BaseException:
                directory_lock.close()
                raise
            # Embedded Chroma uses one owner process per directory.
            self._directory_lock = directory_lock
        return self._client

    def _open(self, model_version: str, *, create: bool = False):
        client = self._get_client()
        name = self._collection_name(model_version)
        if create:
            return client.get_or_create_collection(
                name=name, embedding_function=None,
                configuration={"hnsw": {"space": "cosine"}},
            )
        return client.get_collection(name=name, embedding_function=None)

    def prepare(self, model_version: str) -> None:
        with self.lock:
            try:
                self._open(model_version, create=True)
            except Exception as error:
                raise VectorStoreError("Không mở được kho ChromaDB cục bộ.") from error

    def existing(self, model_version: str, hashes: set[str]) -> set[str]:
        if not hashes:
            return set()
        with self.lock:
            try:
                result = self._open(model_version).get(ids=sorted(hashes), include=["metadatas"])
                return {key for key, meta in zip(result["ids"], result["metadatas"], strict=True)
                        if meta and meta.get("model_version") == model_version and meta.get("input_hash") == key}
            except Exception as error:
                raise VectorStoreError("Không kiểm tra được vector trong ChromaDB.") from error

    def upsert(self, model_version: str, vectors: dict[str, list[float]]) -> None:
        if not vectors:
            return
        with self.lock:
            try:
                self._open(model_version).upsert(
                    ids=list(vectors), embeddings=list(vectors.values()),
                    metadatas=[{"model_version": model_version, "input_hash": digest} for digest in vectors],
                )
            except Exception as error:
                raise VectorStoreError("Không ghi được vector vào ChromaDB.") from error

    def upsert_partition(self, model_version: str, entry: str, vector: list[float], partition: str) -> None:
        with self.lock:
            try:
                self._open(model_version, create=True).upsert(ids=[entry], embeddings=[vector],
                    metadatas=[{"model_version": model_version, "input_hash": entry, "partition": partition}])
            except Exception as error:
                raise VectorStoreError("Không cập nhật được chỉ mục cache.") from error

    def count(self, model_version: str) -> int:
        with self.lock:
            try:
                return self._open(model_version).count()
            except Exception as error:
                raise VectorStoreError("Chỉ mục ChromaDB tạm thời không khả dụng.") from error

    def read_vector(self, model_version: str, digest: str) -> list[float]:
        with self.lock:
            try:
                result = self._open(model_version).get(ids=[digest], include=["embeddings", "metadatas"])
                if result["ids"] == [digest]:
                    meta = result["metadatas"][0]
                    if meta and meta.get("model_version") == model_version and meta.get("input_hash") == digest:
                        return result["embeddings"][0].tolist()
            except Exception as error:
                raise VectorStoreError("Không đọc được vector trong ChromaDB.") from error
            raise VectorStoreError("Vector chưa có trong chỉ mục ChromaDB.")

    def nearest(self, model_version: str, vector: list[float], limit: int,
                hashes: list[str] | None = None, *, partition: str | None = None) -> list[tuple[str, float]]:
        with self.lock:
            try:
                collection = self._open(model_version)
                if hashes == [] or collection.count() == 0:
                    return []
                result = collection.query(query_embeddings=[vector], n_results=limit, ids=hashes,
                                          where={"partition": partition} if partition else None,
                                          include=["distances", "metadatas"])
                return [(key, 1.0 - distance)
                        for key, distance, meta in zip(result["ids"][0], result["distances"][0],
                                                       result["metadatas"][0], strict=True)
                        if meta and meta.get("model_version") == model_version and meta.get("input_hash") == key]
            except Exception as error:
                raise VectorStoreError("Không truy vấn được vector trong ChromaDB.") from error

    def prune(self, model_version: str, active: set[str]) -> None:
        with self.lock:
            try:
                collection = self._open(model_version)
                offset = 0
                while ids := collection.get(limit=512, offset=offset, include=[])["ids"]:
                    obsolete = [key for key in ids if key not in active]
                    if obsolete:
                        collection.delete(ids=obsolete)
                    offset += len(ids) - len(obsolete)
                client = self._get_client()
                keep = self._collection_name(model_version)
                for item in client.list_collections():
                    name = item.name if hasattr(item, "name") else item
                    if name.startswith(self.prefix) and name != keep:
                        client.delete_collection(name)
            except Exception as error:
                raise VectorStoreError("Không dọn được vector cũ trong ChromaDB.") from error

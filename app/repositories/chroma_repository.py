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
        self._closed = False
        self.owner_id: int | None = None
        self._shared = None

    def for_owner(self, owner_id: int):
        scoped = type(self)(self.path)
        scoped.owner_id = owner_id
        scoped.prefix = f"private-{owner_id}-{'c' if self.prefix == 'chatbox-answer-cache-' else 'e'}-"
        scoped._shared = self
        scoped.lock = self.lock
        return scoped

    def _metadata(self, model_version: str, entry: str) -> dict:
        fields = {"model_version": model_version, "input_hash": entry}
        if self.owner_id is not None:
            fields["owner_id"] = self.owner_id
        return fields

    def _matches(self, metadata: dict | None, version: str, entry: str) -> bool:
        return metadata is not None and all(metadata.get(key) == value
                                            for key, value in self._metadata(version, entry).items())

    def _collection_name(self, model_version: str) -> str:
        return self.prefix + sha256(model_version.encode("utf-8")).hexdigest()[:40]

    def _get_client(self):
        if self._shared is not None:
            return self._shared._get_client()
        if self._closed:
            raise VectorStoreError("Chroma repository is closed.")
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

    def close(self) -> None:
        if self._shared is not None:
            raise VectorStoreError("Only the shared Chroma repository can be closed.")
        with self.lock:
            if self._closed:
                return
            # Workers finishing after the shutdown join deadline cannot reopen the store.
            self._closed = True
            if self._client is not None:
                # Keep the filesystem lease until Chroma has stopped its persistent system.
                self._client.close()
                self._client = None
                self._directory_lock.close()
                self._directory_lock = None

    def _open(self, model_version: str, *, create: bool = False):
        client = self._get_client()
        name = self._collection_name(model_version)
        if create:
            return client.get_or_create_collection(
                name=name, embedding_function=None,
                configuration={"hnsw": {"space": "cosine"}},
            )
        return client.get_collection(name=name, embedding_function=None)

    def inspect_count(self) -> int | None:
        """Count this owner's physical vectors without opening a new store."""
        with self.lock:
            client = (self._shared or self)._client
            if client is None:
                return None
            try:
                total = offset = 0
                while collections := client.list_collections(limit=100, offset=offset):
                    for item in collections:
                        name = item.name if hasattr(item, "name") else item
                        if name.startswith(self.prefix):
                            total += client.get_collection(name, embedding_function=None).count()
                    offset += len(collections)
                    if len(collections) < 100:
                        break
                return total
            except Exception as error:
                raise VectorStoreError("Could not inspect Chroma counts") from error

    def inspect_page(self, model_version: str, *, limit: int, offset: int) -> list[dict]:
        with self.lock:
            client = (self._shared or self)._client
            if client is None:
                return []
            try:
                collection = client.get_collection(self._collection_name(model_version), embedding_function=None)
                page = collection.get(limit=limit, offset=offset, include=["metadatas"])
                return [{"vector_id": vector_id, "metadata_matches": self._matches(meta, model_version, vector_id)}
                        for vector_id, meta in zip(page["ids"], page["metadatas"], strict=True)]
            except Exception as error:
                raise VectorStoreError("Could not inspect Chroma vectors") from error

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
                        if self._matches(meta, model_version, key)}
            except Exception as error:
                raise VectorStoreError("Không kiểm tra được vector trong ChromaDB.") from error

    def upsert(self, model_version: str, vectors: dict[str, list[float]]) -> None:
        if not vectors:
            return
        with self.lock:
            try:
                self._open(model_version).upsert(
                    ids=list(vectors), embeddings=list(vectors.values()),
                    metadatas=[self._metadata(model_version, digest) for digest in vectors],
                )
            except Exception as error:
                raise VectorStoreError("Không ghi được vector vào ChromaDB.") from error

    def upsert_partition(self, model_version: str, entry: str, vector: list[float], partition: str) -> None:
        with self.lock:
            try:
                self._open(model_version, create=True).upsert(ids=[entry], embeddings=[vector],
                    metadatas=[dict(self._metadata(model_version, entry), partition=partition)])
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
                    if self._matches(meta, model_version, digest):
                        return result["embeddings"][0].tolist()
            except Exception as error:
                raise VectorStoreError("Không đọc được vector trong ChromaDB.") from error
            raise VectorStoreError("Vector chưa có trong chỉ mục ChromaDB.")

    def nearest(self, model_version: str, vector: list[float], limit: int,
                hashes: list[str] | None = None, *, partition: str | None = None,
                distances: dict | None = None) -> list[tuple[str, float]]:
        with self.lock:
            try:
                collection = self._open(model_version)
                if hashes == [] or collection.count() == 0:
                    return []
                filters = []
                if self.owner_id is not None:
                    filters.append({"owner_id": self.owner_id})
                if partition:
                    filters.append({"partition": partition})
                where = {"$and": filters} if len(filters) == 2 else next(iter(filters), None)
                result = collection.query(query_embeddings=[vector], n_results=limit, ids=hashes,
                                          where=where,
                                          include=["distances", "metadatas"])
                if distances is not None:
                    distances.update((key, (rank, distance)) for rank, (key, distance, meta) in enumerate(
                        zip(result["ids"][0], result["distances"][0], result["metadatas"][0], strict=True), 1
                    ) if self._matches(meta, model_version, key))
                return [(key, 1.0 - distance)
                        for key, distance, meta in zip(result["ids"][0], result["distances"][0],
                                                       result["metadatas"][0], strict=True)
                        if self._matches(meta, model_version, key)]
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

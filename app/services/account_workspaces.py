from dataclasses import dataclass
from pathlib import Path
from threading import Lock, Thread

from app.repositories.chroma_repository import ChromaRepository
from app.repositories.private_repository import PrivateRepository
from app.services.table_migration import start_migration
from app.services.memory_snapshot import MemorySnapshots
from app.services.document_analysis import DocumentWorker
from app.services.semantic_cache import CacheVectors, SemanticCache
from app.services.semantic_search import SemanticSearch


@dataclass
class AccountWorkspace:
    repository: PrivateRepository
    semantic: SemanticSearch
    snapshots: MemorySnapshots
    cache: SemanticCache
    analysis: DocumentWorker
    workers: tuple[Thread, ...]


class AccountWorkspaces:
    def __init__(self, directory: Path):
        self.directory = directory
        self.database = directory / "chatbox.sqlite3"
        self.vectors = ChromaRepository(directory / "chroma")
        self.cache_vectors = CacheVectors(directory / "chroma-cache")
        self.lock = Lock()
        self.accounts: dict[int, AccountWorkspace] = {}

    def get(self, user_id: int) -> AccountWorkspace:
        with self.lock:
            if user_id not in self.accounts:
                repository = PrivateRepository(self.database, self.directory, user_id)
                repository.initialize()
                semantic = SemanticSearch(repository, vectors=self.vectors.for_owner(user_id))
                cache = SemanticCache(semantic, vectors=self.cache_vectors.for_owner(user_id))
                snapshots = MemorySnapshots(repository)
                analysis = DocumentWorker(repository)
                workers = (*semantic.start(), cache.start(), snapshots.start(), analysis.start(),
                           start_migration(repository, semantic.stop))
                self.accounts[user_id] = AccountWorkspace(repository, semantic, snapshots, cache, analysis, workers)
            return self.accounts[user_id]

    def close(self) -> None:
        for workspace in self.accounts.values():
            workspace.semantic.stop.set()
            workspace.analysis.stop.set()
            workspace.cache.stop.set()
            workspace.snapshots.stop.set()
            workspace.snapshots.wake.set()
        for workspace in self.accounts.values():
            for worker in workspace.workers:
                worker.join(timeout=2)
        try:
            self.vectors.close()
        finally:
            self.cache_vectors.close()

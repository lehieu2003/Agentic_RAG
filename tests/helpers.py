"""Shared test doubles."""

import threading

from src.retrieval.base import BaseRetriever


class MemoryRetriever(BaseRetriever):
    """Thread-safe in-memory index keyed like Qdrant points: (doc, chunk_id, version)."""

    def __init__(self):
        self.points = {}
        self._lock = threading.Lock()

    def search(self, query, top_k=5):
        return []

    def index_chunks(self, chunks):
        with self._lock:
            for c in chunks:
                self.points[(c.doc_name, c.chunk_id, c.metadata.get("doc_version"))] = c
        return len(chunks)

    def delete_by_doc_name(self, doc_name):
        with self._lock:
            for k in [k for k in self.points if k[0] == doc_name]:
                del self.points[k]
        return 1

    def delete_by_doc_version(self, doc_name, version):
        with self._lock:
            for k in [k for k in self.points if k[0] == doc_name and k[2] == version]:
                del self.points[k]
        return 1

    def get_indexed_doc_names(self):
        with self._lock:
            return {k[0] for k in self.points}

    def get_indexed_versions(self):
        with self._lock:
            return {(k[0], k[2]) for k in self.points}

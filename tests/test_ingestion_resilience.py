"""Ingestion under connection pressure, DB errors and restarts."""

import io
import threading

from psycopg_pool import ConnectionPool
from psycopg.rows import dict_row

from src.application.ingestion_service import IngestionService
from src.models import DocumentChunk
from src.retrieval.base import BaseRetriever
from src.storage.document_registry import DocumentRegistry
from src.storage.file_archive import FileArchive
from src.storage.lineage_store import LineageStore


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


def _service(pool, upload_dir, retriever):
    return IngestionService(
        retriever=retriever, registry=DocumentRegistry(pool), lineage=LineageStore(pool),
        archive=FileArchive(upload_dir),
    )


def _rows(pool, sql, *params):
    with pool.connection() as conn:
        return conn.execute(sql, params).fetchall()


def test_concurrent_ingestions_do_not_exhaust_small_pool(db_url, tmp_path):
    """Two documents ingested at once with a 2-connection pool both succeed."""
    pool = ConnectionPool(db_url, min_size=1, max_size=2, timeout=5, kwargs={"row_factory": dict_row})
    try:
        retriever = MemoryRetriever()
        service = _service(pool, tmp_path, retriever)
        errors = []

        def go(name, text):
            try:
                service.ingest(name, io.BytesIO(text.encode()))
            except Exception as e:
                errors.append(repr(e))

        threads = [threading.Thread(target=go, args=(f"doc{i}.txt", f"noi dung so {i} " * 50)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert errors == []
        assert {k[0] for k in retriever.points} == {"doc0.txt", "doc1.txt"}
    finally:
        pool.close()


def test_next_version_error_marks_run_failed(db_pool, tmp_path, monkeypatch):
    service = _service(db_pool, tmp_path, MemoryRetriever())

    def boom(self, doc_name):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(DocumentRegistry, "next_version", boom)
    try:
        service.ingest("a.txt", io.BytesIO(b"noi dung " * 50))
    except RuntimeError:
        pass
    assert _rows(db_pool, "SELECT status FROM ingestion_runs WHERE status = 'running'") == []


def test_reconcile_fails_stale_runs_and_drops_orphan_chunks(db_pool, tmp_path):
    retriever = MemoryRetriever()
    service = _service(db_pool, tmp_path, retriever)
    service.ingest("a.txt", io.BytesIO(b"phien ban mot " * 50))          # v1 active
    service.ingest("gone.txt", io.BytesIO(b"tai lieu da xoa " * 50))
    service.delete_document("gone.txt")
    lineage = LineageStore(db_pool)
    stale = lineage.start_run("a.txt", None)                              # crashed mid-run

    def orphan(doc, version, cid):
        return DocumentChunk(chunk_id=cid, doc_name=doc, page_number=1, text="x",
                             metadata={} if version is None else {"doc_version": version})

    retriever.index_chunks([
        orphan("a.txt", 2, "o1"),        # uncommitted v2 of an active doc
        orphan("a.txt", None, "o2"),     # legacy chunk left after a failed switch-over
        orphan("gone.txt", 1, "o3"),     # chunk of a deleted document
        orphan("legacy.txt", None, "o4"),  # legacy doc, never registered: keep
    ])

    report = service.reconcile()

    assert _rows(db_pool, "SELECT status FROM ingestion_runs WHERE id = %s", stale)[0]["status"] == "failed"
    assert retriever.get_indexed_versions() == {("a.txt", 1), ("legacy.txt", None)}
    assert report == {"stale_runs": 1, "orphan_versions": 3}

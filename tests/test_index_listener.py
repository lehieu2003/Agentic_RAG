"""The API's in-memory BM25 follows index changes committed by other processes."""

import threading
import time

import psycopg
import pytest

from src.application.index_listener import IndexChangeListener
from src.models import DocumentChunk, IngestionQuality
from src.retrieval.bm25 import BM25Retriever
from src.storage.document_registry import DocumentRegistry
from src.storage.lineage_store import LineageStore
from src.vector_store.qdrant_store import QdrantVectorStore


def _chunk(doc, cid, text, version):
    meta = {} if version is None else {"doc_version": version}
    return DocumentChunk(chunk_id=cid, doc_name=doc, page_number=1, text=text, metadata=meta)


@pytest.fixture
def qdrant():
    store = QdrantVectorStore(storage_path=":memory:", collection_name="listener_test", vector_size=4)
    yield store
    store.close()


def _put(qdrant, chunks):
    qdrant.upsert_chunks_with_vectors(chunks, [[0.1, 0.2, 0.3, 0.4]] * len(chunks))


def _commit(db_pool, doc, version, chunks):
    registry, lineage = DocumentRegistry(db_pool), LineageStore(db_pool)
    run = lineage.start_run(doc, None)
    registry.commit_version(doc_name=doc, version=version, sha256=f"h{version}", size_bytes=1, pages=1,
                            quality=IngestionQuality(), chunks=chunks, source_id=None, run_id=run)
    return registry


def _texts(bm25, doc):
    return sorted(c.text for c in bm25.chunks if c.doc_name == doc)


def _listener(db_pool, qdrant, bm25, on_reconnect=lambda: None):
    return IndexChangeListener(db_pool.conninfo, DocumentRegistry(db_pool), qdrant, bm25, on_reconnect)


def test_chunks_for_filters_version(qdrant):
    _put(qdrant, [_chunk("a.pdf", "c1", "mot", 1), _chunk("a.pdf", "c1", "hai", 2), _chunk("a.pdf", "c9", "cu", None)])
    assert [c.text for c in qdrant.chunks_for("a.pdf", 2)] == ["hai"]
    assert [c.text for c in qdrant.chunks_for("a.pdf", None)] == ["cu"]


def test_replace_document_swaps_only_that_doc():
    bm25 = BM25Retriever([_chunk("a.pdf", "c1", "mot", 1), _chunk("b.pdf", "c1", "khac", 1)])
    bm25.replace_document("a.pdf", [_chunk("a.pdf", "c2", "hai", 2)])
    assert _texts(bm25, "a.pdf") == ["hai"] and _texts(bm25, "b.pdf") == ["khac"]
    assert bm25.search("hai", 5)[0].chunk.doc_name == "a.pdf"
    bm25.replace_document("a.pdf", [])
    assert _texts(bm25, "a.pdf") == []


def test_handle_loads_only_active_version(db_pool, qdrant):
    v1, v2 = [_chunk("a.pdf", "c1", "phien ban mot", 1)], [_chunk("a.pdf", "c1", "phien ban hai", 2)]
    _put(qdrant, v1 + v2)  # previous version still in Qdrant right after commit
    _commit(db_pool, "a.pdf", 2, v2)
    bm25 = BM25Retriever(v1)
    _listener(db_pool, qdrant, bm25).handle("a.pdf")
    assert _texts(bm25, "a.pdf") == ["phien ban hai"]


def test_handle_drops_deleted_document(db_pool, qdrant):
    v1 = [_chunk("a.pdf", "c1", "noi dung", 1)]
    registry = _commit(db_pool, "a.pdf", 1, v1)
    registry.mark_deleted("a.pdf")
    bm25 = BM25Retriever(v1)
    _listener(db_pool, qdrant, bm25).handle("a.pdf")
    assert _texts(bm25, "a.pdf") == []


def _wait(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_listener_end_to_end(db_pool, qdrant):
    bm25 = BM25Retriever()
    listener = _listener(db_pool, qdrant, bm25)
    listener.start()
    try:
        assert _wait(listener.is_listening)
        chunks = [_chunk("b.pdf", "c1", "van tiet luu", 1)]
        _put(qdrant, chunks)
        _commit(db_pool, "b.pdf", 1, chunks)
        assert _wait(lambda: bm25.search("tiet luu", 3) and bm25.search("tiet luu", 3)[0].chunk.doc_name == "b.pdf")
    finally:
        listener.stop()


def test_reconnect_triggers_rebuild(db_pool, qdrant, db_url):
    calls = []
    listener = _listener(db_pool, qdrant, BM25Retriever(), on_reconnect=lambda: calls.append(1))
    listener.start()
    try:
        assert _wait(listener.is_listening)
        assert _wait(lambda: len(calls) >= 1)  # initial connect rebuilds once
        with psycopg.connect(db_url, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                          "WHERE query ILIKE 'LISTEN%%' AND pid <> pg_backend_pid()")
        assert _wait(lambda: len(calls) >= 2, timeout=10)
    finally:
        listener.stop()
    assert not any(t.name == "index-change-listener" and t.is_alive() for t in threading.enumerate())


def test_full_rebuild_keeps_only_active_versions(monkeypatch):
    """After missed notifications the rebuild must not resurrect uncommitted or replaced versions."""
    from types import SimpleNamespace

    from src.api import main
    from src.retrieval.bm25 import BM25Retriever

    def point(i, doc, version, text):
        meta = {} if version is None else {"doc_version": version}
        return SimpleNamespace(id=i, payload={"chunk_id": f"c{i}", "doc_name": doc, "page_number": 1,
                                              "text": text, "metadata": meta})

    points = [
        point(1, "x.pdf", 1, "phien ban mot dang dung"),
        point(2, "x.pdf", 2, "phien ban hai chua commit"),     # crash mid-ingest
        point(3, "gone.pdf", 1, "tai lieu da xoa"),            # deleted document
        point(4, "legacy.pdf", None, "tai lieu cu chua dang ky"),  # pre-registry upload
    ]
    monkeypatch.setattr(main, "_scroll_all_points", lambda client, collection: iter(points))
    registry = SimpleNamespace(active_versions=lambda: {"x.pdf": 1})
    bm25 = BM25Retriever()
    main._rebuild_bm25(bm25, SimpleNamespace(client=None), registry)
    assert sorted(c.chunk_id for c in bm25.chunks) == ["c1", "c4"]

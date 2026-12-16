"""Connector items flow through the failure-safe ingestion path and own their documents."""

import io
import select
import threading

import psycopg
import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.application.ingestion_service import IngestionService
from src.config import settings
from src.domain.exceptions import DocumentOwnedByConnectorError
from src.models import DocumentChunk
from src.storage.connector_store import ConnectorStore
from src.storage.document_registry import DocumentRegistry
from src.storage.file_archive import FileArchive
from src.storage.lineage_store import LineageStore
from tests.helpers import MemoryRetriever

TEXT = "noi dung tai lieu ky thuat may bom " * 40


@pytest.fixture
def connectors(db_pool):
    return ConnectorStore(db_pool)


@pytest.fixture
def job(connectors):
    c = connectors.create("docs", "folder", {"path": "demo"}, None)
    return connectors.enqueue(c.id, "sync", "manual", retry_failed=False), c


@pytest.fixture
def service(db_pool, connectors, isolated_upload_dir):
    return IngestionService(
        retriever=MemoryRetriever(), registry=DocumentRegistry(db_pool), lineage=LineageStore(db_pool),
        archive=FileArchive(isolated_upload_dir), connectors=connectors,
    )


def _file(tmp_path, name="a.txt", text=TEXT):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _rows(pool, sql, *params):
    with pool.connection() as conn:
        return conn.execute(sql, params).fetchall()


def test_connector_item_links_run_to_job(service, job, tmp_path, db_pool):
    sync_job, _ = job
    res = service.ingest_connector_item("docs__a.txt", _file(tmp_path), "folder", "file:///sources/demo/a.txt",
                                        sync_job.id)
    assert res.version == 1
    run = _rows(db_pool, "SELECT r.sync_job_id, s.source_type, s.uri FROM ingestion_runs r "
                         "JOIN sources s ON s.id = r.source_id WHERE r.doc_name = 'docs__a.txt'")[0]
    assert (run["sync_job_id"], run["source_type"], run["uri"]) == (
        sync_job.id, "folder", "file:///sources/demo/a.txt")


def test_connector_item_ignores_size_limit(service, job, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 0.0001)
    res = service.ingest_connector_item("docs__a.txt", _file(tmp_path), "folder", "file:///a", job[0].id)
    assert res.version == 1


def test_owned_document_refused_for_upload_and_delete(service, job, connectors, tmp_path):
    _, c = job
    service.ingest_connector_item("docs__a.txt", _file(tmp_path), "folder", "file:///a", job[0].id)
    connectors.upsert_item(c.id, "a.txt", "docs__a.txt", fingerprint="f", status="active")
    with pytest.raises(DocumentOwnedByConnectorError) as e:
        service.ingest("docs__a.txt", io.BytesIO(TEXT.encode()))
    assert "docs" in e.value.detail and e.value.status_code == 409
    with pytest.raises(DocumentOwnedByConnectorError):
        service.delete_document("docs__a.txt")


def test_upload_dedup_ignores_connector_docs(service, job, connectors, tmp_path):
    _, c = job
    service.ingest_connector_item("docs__a.txt", _file(tmp_path), "folder", "file:///a", job[0].id)
    connectors.upsert_item(c.id, "a.txt", "docs__a.txt", fingerprint="f", status="active")
    res = service.ingest("mine.txt", io.BytesIO(TEXT.encode("utf-8")))
    assert res.status != "already_exists" and res.version == 1


def test_api_maps_ownership_to_409(isolated_upload_dir, db_pool):
    with TestClient(app, raise_server_exceptions=False) as client:
        store = ConnectorStore(app.state.db_pool)
        c = store.create("docs", "folder", {"path": "demo"}, None)
        store.upsert_item(c.id, "a.txt", "docs__a.txt", fingerprint="f", status="active")
        r = client.delete("/api/v1/files/docs__a.txt")
        assert r.status_code == 409
        r = client.post("/api/v1/upload", files={"file": ("docs__a.txt", io.BytesIO(TEXT.encode()), "text/plain")})
        assert r.status_code == 409


def _listen(db_url):
    conn = psycopg.connect(db_url, autocommit=True)
    conn.execute("LISTEN index_changed")
    return conn


def _drain(conn, timeout=1.0):
    got = []
    if select.select([conn.fileno()], [], [], timeout)[0]:
        got = [n.payload for n in conn.notifies(timeout=0.2)]
    return got


def test_commit_and_remove_notify(service, job, tmp_path, db_url):
    listener = _listen(db_url)
    try:
        service.ingest_connector_item("docs__a.txt", _file(tmp_path), "folder", "file:///a", job[0].id)
        assert _drain(listener) == ["docs__a.txt"]
        service.remove_document("docs__a.txt")
        assert _drain(listener) == ["docs__a.txt"]
    finally:
        listener.close()


def test_failed_ingestion_does_not_notify(service, job, tmp_path, db_url, monkeypatch):
    listener = _listen(db_url)
    try:
        def boom(*a, **k):
            raise RuntimeError("index down")
        monkeypatch.setattr(service._retriever, "index_chunks", boom)
        with pytest.raises(RuntimeError):
            service.ingest_connector_item("docs__a.txt", _file(tmp_path), "folder", "file:///a", job[0].id)
        assert _drain(listener, 0.5) == []
    finally:
        listener.close()


def test_reconcile_skips_locked_document(service, db_pool, tmp_path):
    registry, lineage = DocumentRegistry(db_pool), LineageStore(db_pool)
    service.ingest_connector_item("docs__a.txt", _file(tmp_path), "folder", "file:///a", None)
    # Another process is mid-ingest of v2: it holds the lock, has a running run and indexed chunks.
    run = lineage.start_run("docs__a.txt", None)
    service._retriever.index_chunks([DocumentChunk(chunk_id="new", doc_name="docs__a.txt", page_number=1,
                                                   text="v2", metadata={"doc_version": 2})])
    holding, release = threading.Event(), threading.Event()

    def hold():
        with registry.document_lock("docs__a.txt"):
            holding.set()
            release.wait(10)

    t = threading.Thread(target=hold)
    t.start()
    holding.wait(5)
    try:
        assert service.reconcile() == {"stale_runs": 0, "orphan_versions": 0}
        assert ("docs__a.txt", 2) in service._retriever.get_indexed_versions()
        assert _rows(db_pool, "SELECT status FROM ingestion_runs WHERE id = %s", run)[0]["status"] == "running"
    finally:
        release.set()
        t.join()
    assert service.reconcile() == {"stale_runs": 1, "orphan_versions": 1}
    assert service._retriever.get_indexed_versions() == {("docs__a.txt", 1)}


def test_reconcile_rereads_active_version_under_lock(service, db_pool, tmp_path, monkeypatch):
    """A version committed between the scan and the lock must not be treated as an orphan."""
    service.ingest_connector_item("docs__a.txt", _file(tmp_path), "folder", "file:///a", None)
    registry = service._registry()
    real_active = registry.active_versions
    monkeypatch.setattr(registry, "active_versions", lambda: {"docs__a.txt": 99})  # stale snapshot
    service._registry = lambda: registry
    assert service.reconcile()["orphan_versions"] == 0
    monkeypatch.setattr(registry, "active_versions", real_active)
    assert service._retriever.get_indexed_versions() == {("docs__a.txt", 1)}


def test_job_id_none_is_allowed_for_runs(service, tmp_path, db_pool):
    service.ingest_connector_item("docs__b.txt", _file(tmp_path, "b.txt"), "folder", "file:///b", None)
    assert _rows(db_pool, "SELECT sync_job_id FROM ingestion_runs")[0]["sync_job_id"] is None

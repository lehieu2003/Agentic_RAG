"""Ingestion records lineage, and a failed update never loses the live version."""

import hashlib
import io
import threading
import unicodedata

import pymupdf
import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.application.ingestion_service import IngestionService
from src.config import settings
from src.models import DocumentChunk
from src.storage.document_registry import DocumentRegistry
from src.storage.file_archive import FileArchive
from src.storage.lineage_store import LineageStore


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    d = tmp_path / "uploads"
    d.mkdir()
    monkeypatch.setattr(settings, "upload_dir", str(d))
    return d


@pytest.fixture
def client(upload_dir):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _pdf(text: str) -> bytes:
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


A = _pdf("Bom ly tam cong nghiep co ap suat lam viec toi da 10 bar.")
B = _pdf("Bom ly tam cong nghiep co ap suat lam viec toi da 16 bar, ban moi.")


def _upload(client, name, data):
    return client.post("/api/v1/upload", files={"file": (name, io.BytesIO(data), "application/pdf")})


def _rows(sql, *params):
    with app.state.db_pool.connection() as conn:
        return conn.execute(sql, params).fetchall()


def _indexed_versions(doc):
    store = app.state.vector_store
    points, _ = store.client.scroll(collection_name=store.collection_name, limit=1000, with_payload=True)
    dense = {p.payload["metadata"].get("doc_version") for p in points if p.payload["doc_name"] == doc}
    sparse = {c.metadata.get("doc_version") for c in app.state.bm25_retriever.chunks if c.doc_name == doc}
    return dense, sparse


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def test_ingest_records_source_run_and_chunks(client, upload_dir):
    r = _upload(client, "a.pdf", A)
    assert r.status_code == 200, r.text
    src = _rows("SELECT * FROM sources")
    assert len(src) == 1 and src[0]["source_type"] == "upload"
    assert src[0]["uri"].endswith(f".versions/{_sha(A)}.pdf")
    assert (upload_dir / ".versions" / f"{_sha(A)}.pdf").read_bytes() == A
    runs = _rows("SELECT status FROM ingestion_runs")
    assert [x["status"] for x in runs] == ["succeeded"]
    assert len(_rows("SELECT id FROM chunks")) == r.json()["chunks_indexed"]
    assert (upload_dir / "a.pdf").read_bytes() == A


def test_failed_update_keeps_v1(client, upload_dir, monkeypatch):
    assert _upload(client, "a.pdf", A).status_code == 200

    def boom(self, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(DocumentRegistry, "commit_version", boom)
    assert _upload(client, "a.pdf", B).status_code >= 500
    assert _indexed_versions("a.pdf") == ({1}, {1})
    assert (upload_dir / "a.pdf").read_bytes() == A
    monkeypatch.undo()
    history = DocumentRegistry(app.state.db_pool).history("a.pdf")
    assert [(v.version, v.status) for v in history] == [(1, "active")]
    last = _rows("SELECT status, error FROM ingestion_runs ORDER BY started_at DESC LIMIT 1")[0]
    assert last["status"] == "failed" and "db down" in last["error"]


def test_failed_extraction_on_update_keeps_v1(client, upload_dir):
    assert _upload(client, "a.pdf", A).status_code == 200
    r = _upload(client, "a.pdf", b"%PDF-1.4 definitely not a pdf")
    assert r.status_code >= 400
    assert _indexed_versions("a.pdf") == ({1}, {1})
    assert (upload_dir / "a.pdf").read_bytes() == A
    assert DocumentRegistry(app.state.db_pool).latest_active("a.pdf").version == 1


def test_successful_update_removes_only_old_chunks(client, upload_dir):
    _upload(client, "a.pdf", A)
    r = _upload(client, "a.pdf", B)
    assert r.json()["status"] == "updated" and r.json()["version"] == 2
    assert _indexed_versions("a.pdf") == ({2}, {2})
    assert (upload_dir / "a.pdf").read_bytes() == B
    per_version = _rows(
        "SELECT dv.version, count(c.id) AS n FROM document_versions dv "
        "JOIN chunks c ON c.document_version_id = dv.id GROUP BY dv.version ORDER BY dv.version"
    )
    assert [x["version"] for x in per_version] == [1, 2]


def test_duplicate_upload_records_skipped_run(client):
    _upload(client, "a.pdf", A)
    r = _upload(client, "a.pdf", A)
    assert r.json()["status"] == "already_exists"
    assert sorted(x["status"] for x in _rows("SELECT status FROM ingestion_runs")) == ["skipped", "succeeded"]


def test_revert_to_old_content_creates_v3(client, upload_dir):
    _upload(client, "a.pdf", A)
    _upload(client, "a.pdf", B)
    r = _upload(client, "a.pdf", A)
    assert r.status_code == 200, r.text
    history = DocumentRegistry(app.state.db_pool).history("a.pdf")
    assert [v.version for v in history] == [1, 2, 3]
    assert history[-1].status == "active"
    assert _indexed_versions("a.pdf") == ({3}, {3})


def test_nfd_filename_resolves_lineage(client):
    nfd = unicodedata.normalize("NFD", "tài liệu.pdf")
    assert _upload(client, nfd, A).status_code == 200
    history = DocumentRegistry(app.state.db_pool).history("tài liệu.pdf")
    assert [v.version for v in history] == [1]
    assert _rows("SELECT original_name FROM sources")[0]["original_name"] is not None


def test_delete_keeps_archive_and_chunks(client, upload_dir):
    _upload(client, "a.pdf", A)
    assert client.delete("/api/v1/files/a.pdf").status_code == 200
    assert (upload_dir / ".versions" / f"{_sha(A)}.pdf").exists()
    assert len(_rows("SELECT id FROM chunks")) > 0
    assert DocumentRegistry(app.state.db_pool).history("a.pdf")[0].status == "deleted"


def test_list_documents_ignores_versions_dir(client):
    _upload(client, "a.pdf", A)
    names = [f["filename"] for f in client.get("/api/v1/files").json()]
    assert names == ["a.pdf"]


def test_background_update_records_lineage(client):
    _upload(client, "a.pdf", A)
    r = client.post("/api/v1/upload?mode=background",
                    files={"file": ("a.pdf", io.BytesIO(B), "application/pdf")})
    assert r.status_code == 202
    job = client.get(f"/api/v1/upload/jobs/{r.json()['job_id']}").json()
    assert job["status"] == "success", job
    assert job["result"]["version"] == 2
    assert _indexed_versions("a.pdf") == ({2}, {2})


def test_reupload_of_legacy_unversioned_doc_replaces_legacy_chunks(client, upload_dir):
    legacy = DocumentChunk(chunk_id="legacy1", doc_name="a.pdf", page_number=1, text="old text")
    app.state.retriever.index_chunks([legacy])
    (upload_dir / "a.pdf").write_bytes(b"old bytes")
    r = _upload(client, "a.pdf", A)
    assert r.status_code == 200, r.text
    assert _indexed_versions("a.pdf") == ({1}, {1})


def test_concurrent_same_name_uploads_serialize(client, upload_dir):
    pool = app.state.db_pool
    service = IngestionService(
        retriever=app.state.retriever, ocr_engine=app.state.ocr_engine,
        embedding_model=app.state.embedding_model, registry=DocumentRegistry(pool),
        lineage=LineageStore(pool), archive=FileArchive(upload_dir),
    )
    errors = []

    def go(data):
        try:
            service.ingest("a.pdf", io.BytesIO(data))
        except Exception as e:  # pragma: no cover - surfaced by the assertion below
            errors.append(e)

    threads = [threading.Thread(target=go, args=(d,)) for d in (A, B)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert not _rows("SELECT id FROM ingestion_runs WHERE status = 'running'")
    history = DocumentRegistry(pool).history("a.pdf")
    assert [v.version for v in history] == [1, 2]
    active = history[-1].version
    assert _indexed_versions("a.pdf") == ({active}, {active})


def test_partial_index_failure_removes_new_chunks(client, upload_dir, monkeypatch):
    """Dense index succeeded, sparse raised: no v2 chunk may stay searchable."""
    from src.retrieval.bm25 import BM25Retriever

    assert _upload(client, "a.pdf", A).status_code == 200

    def sparse_boom(self, chunks):
        raise RuntimeError("bm25 down")

    monkeypatch.setattr(BM25Retriever, "index_chunks", sparse_boom)
    assert _upload(client, "a.pdf", B).status_code >= 500
    assert _indexed_versions("a.pdf") == ({1}, {1})


def test_same_bytes_reindex_when_missing_from_index(client):
    """Points lost (collection reset): re-uploading the same file must re-index it."""
    assert _upload(client, "a.pdf", A).status_code == 200
    app.state.retriever.delete_by_doc_name("a.pdf")
    r = _upload(client, "a.pdf", A)
    assert r.status_code == 200 and r.json()["status"] != "already_exists", r.text
    dense, sparse = _indexed_versions("a.pdf")
    assert dense == sparse == {2}


def _service(upload_dir):
    pool = app.state.db_pool
    return IngestionService(
        retriever=app.state.retriever, ocr_engine=app.state.ocr_engine,
        embedding_model=app.state.embedding_model, registry=DocumentRegistry(pool),
        lineage=LineageStore(pool), archive=FileArchive(upload_dir),
    )


def test_delete_during_update_stays_deleted(client, upload_dir, monkeypatch):
    """A delete issued while an update is in flight wins after the update finishes."""
    assert _upload(client, "a.pdf", A).status_code == 200
    started, proceed = threading.Event(), threading.Event()
    original = IngestionService._extract_and_chunk

    def slow_extract(self, *args, **kwargs):
        started.set()
        proceed.wait(10)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(IngestionService, "_extract_and_chunk", slow_extract)
    service = _service(upload_dir)
    errors = []

    def run(fn):
        try:
            fn()
        except Exception as e:  # pragma: no cover - surfaced below
            errors.append(e)

    t_up = threading.Thread(target=run, args=(lambda: service.ingest("a.pdf", io.BytesIO(B)),))
    t_up.start()
    assert started.wait(10)
    t_del = threading.Thread(target=run, args=(lambda: service.delete_document("a.pdf"),))
    t_del.start()
    t_del.join(0.5)
    proceed.set()
    t_up.join(30)
    t_del.join(30)

    assert not errors
    assert DocumentRegistry(app.state.db_pool).latest_active("a.pdf") is None
    assert _indexed_versions("a.pdf") == (set(), set())
    assert not (upload_dir / "a.pdf").exists()

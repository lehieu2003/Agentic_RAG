"""Content-hash deduplication, document versioning, and ingestion metrics."""

import hashlib
import io

import pymupdf
import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.config import settings


@pytest.fixture
def client(tmp_path, monkeypatch):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    monkeypatch.setattr(settings, "upload_dir", str(upload_dir))
    with TestClient(app) as c:
        yield c


def _pdf(text: str) -> bytes:
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def _upload(client, name, data):
    return client.post("/api/v1/upload", files={"file": (name, io.BytesIO(data), "application/pdf")})


def test_first_upload_is_version_1_with_hash_and_quality(client):
    data = _pdf("Bom ly tam cong nghiep co ap suat lam viec toi da 10 bar.")
    r = _upload(client, "v1.pdf", data)
    body = r.json()
    assert r.status_code == 200
    assert body["status"] == "success"
    assert body["version"] == 1
    assert body["sha256"] == hashlib.sha256(data).hexdigest()
    assert body["quality"]["chunks_total"] == body["chunks_indexed"] >= 1
    assert body["quality"]["empty_pages"] == 0


def test_same_name_different_content_creates_new_version(client):
    _upload(client, "doc.pdf", _pdf("Noi dung phien ban thu nhat ve may bom."))
    r2 = _upload(client, "doc.pdf", _pdf("Noi dung phien ban thu hai hoan toan khac ve van dieu tiet."))
    body = r2.json()
    assert body["status"] == "updated"
    assert body["version"] == 2

    history = client.get("/api/v1/documents/doc.pdf/versions").json()
    assert [(v["version"], v["status"]) for v in history] == [(1, "superseded"), (2, "active")]
    assert history[0]["sha256"] != history[1]["sha256"]


def test_update_replaces_old_chunks(client):
    _upload(client, "doc.pdf", _pdf("Alpha unique marker zebra."))
    _upload(client, "doc.pdf", _pdf("Beta unique marker giraffe."))
    retriever = app.state.retriever
    texts = [
        r.chunk.text
        for r in retriever.search("unique marker", top_k=20)
        if r.chunk.doc_name == "doc.pdf"
    ]
    assert texts, "new version must be searchable"
    assert all("zebra" not in t for t in texts)
    assert any("giraffe" in t for t in texts)
    assert all(r.chunk.metadata.get("doc_version") == 2 for r in retriever.search("unique marker", top_k=20)
               if r.chunk.doc_name == "doc.pdf")


def test_identical_content_under_other_name_is_deduplicated(client):
    data = _pdf("Noi dung giong het nhau giua hai ten file.")
    _upload(client, "original.pdf", data)
    r = _upload(client, "copy.pdf", data)
    body = r.json()
    assert body["status"] == "already_exists"
    assert body["duplicate_of"] == "original.pdf"
    assert body["chunks_indexed"] == 0
    names = {f["filename"] for f in client.get("/api/v1/files").json()}
    assert "copy.pdf" not in names
    assert not (client.get("/api/v1/files/copy.pdf").status_code == 200)


def test_same_name_same_content_is_still_deduplicated(client):
    data = _pdf("Trung lap hoan toan.")
    _upload(client, "same.pdf", data)
    body = _upload(client, "same.pdf", data).json()
    assert body["status"] == "already_exists"
    assert body["duplicate_of"] == "same.pdf"


def test_versions_endpoint_404_for_unknown_document(client):
    assert client.get("/api/v1/documents/nope.pdf/versions").status_code == 404


def test_delete_marks_registry_and_allows_reupload(client):
    data = _pdf("Se bi xoa roi nap lai.")
    _upload(client, "gone.pdf", data)
    assert client.delete("/api/v1/files/gone.pdf").status_code == 200
    history = client.get("/api/v1/documents/gone.pdf/versions").json()
    assert history[0]["status"] == "deleted"
    again = _upload(client, "gone.pdf", data).json()
    assert again["status"] == "updated"  # version 2 of a previously deleted doc
    assert again["version"] == 2


def test_ingestion_metrics_aggregate(client):
    _upload(client, "a.pdf", _pdf("Tai lieu A noi ve bom."))
    _upload(client, "b.pdf", _pdf("Tai lieu B noi ve van."))
    _upload(client, "b.pdf", _pdf("Tai lieu B phien ban moi noi ve dong co."))
    m = client.get("/api/v1/ingestion/metrics").json()
    assert m["active_documents"] == 2
    assert m["superseded_versions"] == 1
    assert m["total_chunks"] >= 2


def test_background_mode_update_gets_new_version(client):
    _upload(client, "bg.pdf", _pdf("Ban dau cua tai lieu nen."))
    r = client.post(
        "/api/v1/upload?mode=background",
        files={"file": ("bg.pdf", io.BytesIO(_pdf("Ban cap nhat cua tai lieu nen.")), "application/pdf")},
    )
    assert r.status_code == 202
    job = client.get(f"/api/v1/upload/jobs/{r.json()['job_id']}").json()
    assert job["status"] == "success"
    assert job["result"]["version"] == 2

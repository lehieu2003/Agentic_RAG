"""Lineage endpoints: answer -> chunks -> version -> source, and version -> answers."""

import io
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.application.chat_service import ChatService
from src.config import settings
from src.models import Citation, QAResponse


@pytest.fixture
def client(tmp_path, monkeypatch):
    d = tmp_path / "uploads"
    d.mkdir()
    monkeypatch.setattr(settings, "upload_dir", str(d))
    with TestClient(app) as c:
        yield c


def _pdf(text):
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


A = _pdf("Bom ly tam cong nghiep co ap suat lam viec toi da 10 bar.")
B = _pdf("May nen khi truc vit dung dau boi tron tong hop.")


class FakeAgent:
    def __init__(self, response):
        self.response = response

    def answer(self, question, top_k=5, history=None):
        return self.response


def _upload(client, name, data):
    r = client.post("/api/v1/upload", files={"file": (name, io.BytesIO(data), "application/pdf")})
    assert r.status_code == 200, r.text


def _ask(question="ap suat toi da?", cite=True):
    hits = app.state.retriever.search("ap suat", top_k=2)
    citations = [Citation(doc_name=hits[0].chunk.doc_name, page_number=hits[0].chunk.page_number)] if cite else []
    resp = QAResponse(answer="10 bar", retrieved_chunks=hits, citations=citations, standalone_question=question)
    return ChatService(FakeAgent(resp), app.state.session_store, 5).answer(question)


def test_message_lineage_full_chain(client):
    _upload(client, "a.pdf", A)
    out = _ask()
    r = client.get(f"/api/v1/messages/{out.message_id}/lineage")
    assert r.status_code == 200
    body = r.json()
    assert body["lineage_available"] is True
    assert body["session_id"] == out.session_id
    first = body["chunks"][0]
    assert first["rank"] == 1 and first["cited"] is True
    assert first["doc_name"] == "a.pdf" and first["doc_version"] == 1
    assert "10 bar" in first["text"]
    assert first["sha256"] and first["ingestion_run_id"]
    assert first["source_type"] == "upload" and first["original_name"] == "a.pdf"
    assert first["quality"]["pages_total"] == 1


def test_lineage_survives_update_and_delete(client):
    _upload(client, "a.pdf", A)
    out = _ask()
    _upload(client, "a.pdf", B)
    assert client.delete("/api/v1/files/a.pdf").status_code == 200
    chunk = client.get(f"/api/v1/messages/{out.message_id}/lineage").json()["chunks"][0]
    assert chunk["doc_version"] == 1
    assert "10 bar" in chunk["text"]
    assert Path(chunk["source_uri"]).is_file()


def test_usages_lists_messages_for_version(client):
    _upload(client, "a.pdf", A)
    first, second = _ask("cau 1?"), _ask("cau 2?")
    _upload(client, "a.pdf", B)
    r = client.get("/api/v1/documents/a.pdf/versions/1/usages")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 2
    assert {i["message_id"] for i in body["items"]} == {first.message_id, second.message_id}
    assert body["items"][0]["chunks_used"] >= 1
    assert body["items"][0]["question"] in {"cau 1?", "cau 2?"}
    assert client.get("/api/v1/documents/a.pdf/versions/2/usages").json()["total"] == 0


def test_usages_pagination(client):
    _upload(client, "a.pdf", A)
    for i in range(3):
        _ask(f"q{i}")
    body = client.get("/api/v1/documents/a.pdf/versions/1/usages?limit=2&offset=2").json()
    assert body["total"] == 3 and len(body["items"]) == 1


def test_lineage_404_for_user_message(client):
    _upload(client, "a.pdf", A)
    out = _ask()
    with app.state.db_pool.connection() as conn:
        user_id = conn.execute(
            "SELECT id FROM messages WHERE session_id = %s AND role = 'user'", (out.session_id,)
        ).fetchone()["id"]
    assert client.get(f"/api/v1/messages/{user_id}/lineage").status_code == 404
    assert client.get("/api/v1/messages/nope/lineage").status_code == 404


def test_usages_404_unknown_version(client):
    _upload(client, "a.pdf", A)
    assert client.get("/api/v1/documents/a.pdf/versions/9/usages").status_code == 404
    assert client.get("/api/v1/documents/zzz.pdf/versions/1/usages").status_code == 404


def test_old_message_lineage_unavailable(client):
    sid = app.state.session_store.create_session(title="old")
    mid = app.state.session_store.add_message(sid, "assistant", "old answer")
    body = client.get(f"/api/v1/messages/{mid}/lineage").json()
    assert body["lineage_available"] is False and body["chunks"] == []


def test_versions_endpoint_backward_compatible(client):
    _upload(client, "a.pdf", A)
    v = client.get("/api/v1/documents/a.pdf/versions").json()[0]
    assert {"doc_name", "version", "sha256", "size_bytes", "status", "pages", "chunks",
            "quality", "created_at"} <= set(v)
    assert v["source_uri"].endswith(".pdf") and v["ingestion_run_id"]


def test_lineage_shows_sync_job_for_connector_documents(client, tmp_path):
    """An answer citing a connector document traces back to the sync job that brought it in."""
    from src.api.dependencies import get_ingestion_service
    from src.storage.connector_store import ConnectorStore

    store = ConnectorStore(app.state.db_pool)
    connector = store.create("manuals", "folder", {"path": "demo"}, None)
    job = store.enqueue(connector.id, "sync", "manual", retry_failed=False)
    src = tmp_path / "bom.txt"
    src.write_text("Bom ly tam cong nghiep co ap suat lam viec toi da 10 bar. " * 5, encoding="utf-8")
    service = get_ingestion_service(type("Req", (), {"app": app})())
    service.ingest_connector_item("manuals__bom.txt", src, "folder", "file:///sources/demo/bom.txt", job.id)

    _upload(client, "a.pdf", A)
    out = _ask()
    chunks = client.get(f"/api/v1/messages/{out.message_id}/lineage").json()["chunks"]
    by_doc = {c["doc_name"]: c for c in chunks}
    assert by_doc["manuals__bom.txt"]["sync_job_id"] == str(job.id)
    assert by_doc["manuals__bom.txt"]["connector"] == "manuals"
    assert by_doc["a.pdf"]["sync_job_id"] is None and by_doc["a.pdf"]["connector"] is None

"""Each persisted answer records which chunks (and which document versions) it used."""

import io

import pymupdf
import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.application.chat_service import ChatService
from src.config import settings
from src.models import Citation, DocumentChunk, QAResponse, RetrievalResult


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


# Same first 30 characters -> identical chunk_id in v1 and v2.
A = _pdf("Bom ly tam cong nghiep co ap suat lam viec toi da 10 bar.")
B = _pdf("Bom ly tam cong nghiep co ap suat lam viec toi da 16 bar, ban moi.")


class FakeAgent:
    def __init__(self, response):
        self.response = response

    def answer(self, question, top_k=5, history=None):
        return self.response

    def stream_answer(self, question, top_k=5, history=None):
        yield ("step", "retrieve")
        yield ("answer", self.response)


def _upload(client, name, data):
    r = client.post("/api/v1/upload", files={"file": (name, io.BytesIO(data), "application/pdf")})
    assert r.status_code == 200, r.text


def _service(response):
    return ChatService(agent=FakeAgent(response), session_store=app.state.session_store, default_top_k=5)


def _rows(sql, *params):
    with app.state.db_pool.connection() as conn:
        return conn.execute(sql, params).fetchall()


def _retrievals(message_id):
    return _rows("SELECT * FROM answer_retrievals WHERE message_id = %s ORDER BY rank", message_id)


def test_answer_records_retrievals_with_versions(client):
    _upload(client, "a.pdf", A)
    hits = app.state.retriever.search("ap suat", top_k=3)
    assert hits
    resp = QAResponse(answer="10 bar [a.pdf, trang 1]", retrieved_chunks=hits,
                      citations=[Citation(doc_name="a.pdf", page_number=1)])
    out = _service(resp).answer("ap suat?")
    assert out.message_id
    rows = _retrievals(out.message_id)
    assert [r["rank"] for r in rows] == list(range(1, len(hits) + 1))
    assert rows[0]["cited"] is True
    assert rows[0]["doc_version"] == 1
    assert rows[0]["chunk_row_id"] is not None
    assert _rows("SELECT lineage_recorded FROM messages WHERE id = %s", out.message_id)[0]["lineage_recorded"]


def test_same_chunk_id_resolves_to_used_version(client):
    _upload(client, "a.pdf", A)
    v1_hits = app.state.retriever.search("ap suat", top_k=1)
    _upload(client, "a.pdf", B)
    out = _service(QAResponse(answer="x", retrieved_chunks=v1_hits)).answer("q")
    row = _retrievals(out.message_id)[0]
    used = _rows(
        "SELECT dv.version FROM chunks c JOIN document_versions dv ON dv.id = c.document_version_id "
        "WHERE c.id = %s", row["chunk_row_id"],
    )[0]
    assert used["version"] == 1
    assert len(_rows("SELECT id FROM chunks WHERE chunk_id = %s", row["chunk_id"])) == 2


def test_legacy_payload_without_version(client):
    legacy = DocumentChunk(chunk_id="old1", doc_name="old.pdf", page_number=3, text="x")
    out = _service(QAResponse(answer="x", retrieved_chunks=[RetrievalResult(chunk=legacy, score=0.4)])).answer("q")
    row = _retrievals(out.message_id)[0]
    assert row["doc_version"] is None and row["chunk_row_id"] is None
    assert (row["doc_name"], row["page_number"], row["cited"]) == ("old.pdf", 3, False)


def test_abstain_without_chunks_sets_flag(client):
    out = _service(QAResponse(answer="Không đủ thông tin", abstained=True)).answer("q")
    assert _retrievals(out.message_id) == []
    assert _rows("SELECT lineage_recorded FROM messages WHERE id = %s", out.message_id)[0]["lineage_recorded"]


def test_user_message_has_no_lineage_flag(client):
    out = _service(QAResponse(answer="x")).answer("q")
    user = _rows(
        "SELECT lineage_recorded FROM messages WHERE session_id = %s AND role = 'user'", out.session_id
    )[0]
    assert user["lineage_recorded"] is False


def test_stream_path_records_lineage(client):
    legacy = DocumentChunk(chunk_id="s1", doc_name="s.pdf", page_number=1, text="x")
    events = list(_service(QAResponse(answer="x", retrieved_chunks=[RetrievalResult(chunk=legacy, score=1.0)]))
                  .answer_stream("q"))
    answer = next(e for e in events if e["type"] == "answer")["response"]
    assert answer.message_id
    assert len(_retrievals(answer.message_id)) == 1

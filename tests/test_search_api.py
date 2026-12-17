"""Retrieval-only search: ranked passages with document, page and version, no LLM call."""

import io

import pymupdf
import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.application.search_service import SearchService
from src.config import settings
from src.models import DocumentChunk, RetrievalResult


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


def _upload(client, name, data):
    r = client.post("/api/v1/upload", files={"file": (name, io.BytesIO(data), "application/pdf")})
    assert r.status_code == 200, r.text


def test_search_returns_ranked_hits_with_page_and_version(client):
    _upload(client, "a.pdf", _pdf("Bom ly tam cong nghiep co ap suat lam viec toi da 10 bar."))
    r = client.post("/api/v1/search", json={"query": "ap suat toi da", "top_k": 3})
    assert r.status_code == 200, r.text
    hits = r.json()["hits"]
    assert hits, "expected at least one hit"
    first = hits[0]
    assert first["doc_name"] == "a.pdf"
    assert first["page_number"] == 1
    assert first["version"] == 1
    assert "10 bar" in first["text"]
    assert isinstance(first["score"], float)


def test_search_empty_index_returns_no_hits(client):
    r = client.post("/api/v1/search", json={"query": "anything"})
    assert r.status_code == 200, r.text
    assert r.json() == {"hits": []}


def test_search_validates_input(client):
    assert client.post("/api/v1/search", json={"query": ""}).status_code == 422
    assert client.post("/api/v1/search", json={"query": "x", "top_k": 0}).status_code == 422
    assert client.post("/api/v1/search", json={"query": "x", "top_k": 21}).status_code == 422


def test_search_requires_api_key_when_set(client, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "k")
    assert client.post("/api/v1/search", json={"query": "x"}).status_code == 401
    r = client.post("/api/v1/search", json={"query": "x"}, headers={"X-API-Key": "k"})
    assert r.status_code == 200


def _result(i):
    chunk = DocumentChunk(chunk_id=f"c{i}", doc_name=f"d{i}.pdf", page_number=i, text=f"t{i}",
                          metadata={"doc_version": 2})
    return RetrievalResult(chunk=chunk, score=1.0 / i)


class _Retriever:
    def __init__(self):
        self.calls = []

    def search(self, query, top_k=5):
        self.calls.append(top_k)
        return [_result(i) for i in (1, 2, 3)]


class _BrokenReranker:
    def rerank(self, query, candidates, top_k=5):
        raise RuntimeError("model crashed")


def test_search_falls_back_when_reranker_fails():
    retriever = _Retriever()
    hits = SearchService(retriever, _BrokenReranker(), candidate_pool_size=25).search("q", top_k=2)
    assert [(h.doc_name, h.page_number, h.version) for h in hits] == [("d1.pdf", 1, 2), ("d2.pdf", 2, 2)]
    assert retriever.calls == [25]

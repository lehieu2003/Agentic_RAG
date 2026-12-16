"""OpenLineage events for ingestion runs; emission never breaks ingestion."""

import io
import uuid

import pymupdf
import pytest
from fastapi.testclient import TestClient
from openlineage.client.serde import Serde
from openlineage.client.transport.transport import Transport

from src.api.main import app
from src.config import settings
from src.lineage.openlineage_emitter import NullEmitter, OpenLineageEmitter, build_emitter
from src.models import DocumentVersion, IngestionQuality


class RecordingTransport(Transport):
    kind = "recording"

    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(Serde.to_dict(event))


class FailingTransport(Transport):
    kind = "failing"

    def emit(self, event):
        raise ConnectionError("marquez down")


def _emitter(transport):
    return OpenLineageEmitter(
        url="http://marquez:5000", namespace="agentic-rag",
        qdrant_namespace="qdrant://cloud.example", collection="docs", transport=transport,
    )


def _version():
    return DocumentVersion(
        doc_name="a.pdf", version=2, sha256="abc", size_bytes=10, status="active", pages=3,
        chunks=7, quality=IngestionQuality(ocr_ratio=0.5, pages_total=3), created_at="2026-12-16T00:00:00+00:00",
    )


def test_emits_start_and_complete_with_quality_facets():
    t = RecordingTransport()
    em = _emitter(t)
    run_id = uuid.uuid4()
    em.run_started(run_id, "a.pdf", "/data/.versions/abc.pdf")
    em.run_completed(run_id, "a.pdf", "/data/.versions/abc.pdf", _version())
    em.flush()
    start, complete = t.events
    assert (start["eventType"], complete["eventType"]) == ("START", "COMPLETE")
    assert start["run"]["runId"] == complete["run"]["runId"] == str(run_id)
    assert (complete["job"]["namespace"], complete["job"]["name"]) == ("agentic-rag", "ingest_document")
    inp = complete["inputs"][0]
    assert inp["namespace"].startswith("file://") and inp["name"] == "/data/.versions/abc.pdf"
    out = complete["outputs"][0]
    assert (out["namespace"], out["name"]) == ("qdrant://cloud.example", "docs")
    assert out["outputFacets"]["outputStatistics"]["rowCount"] == 7
    q = out["facets"]["ragIngestionQuality"]
    assert q["docName"] == "a.pdf" and q["docVersion"] == 2 and q["sha256"] == "abc"
    assert q["quality"]["ocr_ratio"] == 0.5


def test_emits_fail_on_error():
    t = RecordingTransport()
    em = _emitter(t)
    run_id = uuid.uuid4()
    em.run_failed(run_id, "a.pdf", "/x.pdf", "boom")
    em.flush()
    assert t.events[0]["eventType"] == "FAIL"
    assert t.events[0]["run"]["facets"]["errorMessage"]["message"] == "boom"


def test_transport_error_is_swallowed():
    em = _emitter(FailingTransport())
    em.run_started(uuid.uuid4(), "a.pdf", "/x.pdf")
    em.flush()  # no exception


def test_null_emitter_when_url_empty(monkeypatch):
    monkeypatch.setattr(settings, "openlineage_url", "")
    assert isinstance(build_emitter(settings), NullEmitter)
    monkeypatch.setattr(settings, "openlineage_url", "http://localhost:5000")
    assert isinstance(build_emitter(settings), OpenLineageEmitter)


@pytest.fixture
def client(tmp_path, monkeypatch):
    d = tmp_path / "uploads"
    d.mkdir()
    monkeypatch.setattr(settings, "upload_dir", str(d))
    with TestClient(app) as c:
        yield c


def test_transport_error_does_not_break_ingest(client):
    app.state.lineage_emitter = _emitter(FailingTransport())
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 72), "Bom ly tam 10 bar.")
    data = doc.tobytes()
    r = client.post("/api/v1/upload", files={"file": ("a.pdf", io.BytesIO(data), "application/pdf")})
    assert r.status_code == 200 and r.json()["status"] == "success"


def test_ingest_emits_through_app_emitter(client):
    t = RecordingTransport()
    app.state.lineage_emitter = _emitter(t)
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 72), "Bom ly tam 10 bar.")
    client.post("/api/v1/upload", files={"file": ("a.pdf", io.BytesIO(doc.tobytes()), "application/pdf")})
    app.state.lineage_emitter.flush()
    assert [e["eventType"] for e in t.events] == ["START", "COMPLETE"]


def test_document_run_carries_parent_sync_job():
    t = RecordingTransport()
    em = _emitter(t)
    job_id = uuid.uuid4()
    em.run_started(uuid.uuid4(), "minio-docs__a.pdf", "s3://rag-docs/a.pdf", parent=(job_id, "sync_minio-docs"))
    em.flush()
    parent = t.events[0]["run"]["facets"]["parent"]
    assert parent["run"]["runId"] == str(job_id)
    assert (parent["job"]["namespace"], parent["job"]["name"]) == ("agentic-rag", "sync_minio-docs")


def test_sync_events_use_sync_job_and_counts():
    t = RecordingTransport()
    em = _emitter(t)
    job_id = uuid.uuid4()
    em.sync_started(job_id, "minio-docs", "s3://rag-docs/")
    em.sync_completed(job_id, "minio-docs", "s3://rag-docs/", {"added": 2, "updated": 1, "unchanged": 5})
    em.sync_failed(uuid.uuid4(), "minio-docs", "s3://rag-docs/", "listing failed")
    em.flush()
    assert [e["eventType"] for e in t.events] == ["START", "COMPLETE", "FAIL"]
    assert {e["job"]["name"] for e in t.events} == {"sync_minio-docs"}
    assert t.events[1]["run"]["runId"] == str(job_id)
    assert t.events[1]["outputs"][0]["outputFacets"]["outputStatistics"]["rowCount"] == 3
    assert t.events[2]["run"]["facets"]["errorMessage"]["message"] == "listing failed"

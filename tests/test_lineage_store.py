"""Lineage schema: sources, ingestion runs and the atomic version commit."""

import psycopg
import pytest

from src.models import DocumentChunk, IngestionQuality
from src.storage.document_registry import DocumentRegistry
from src.storage.lineage_store import LineageStore


def _chunks(n=3, dup=False):
    ids = ["c0"] * n if dup else [f"c{i}" for i in range(n)]
    return [
        DocumentChunk(chunk_id=cid, doc_name="a.pdf", page_number=1, text=f"text {i}",
                      metadata={"chunk_index": i, "token_count": 5})
        for i, cid in enumerate(ids)
    ]


def _commit(reg, store, chunks, version=1):
    source_id = store.upsert_source("upload", "/x/.versions/abc.pdf", "a.pdf")
    run_id = store.start_run("a.pdf", source_id)
    v = reg.commit_version(
        doc_name="a.pdf", version=version, sha256="abc", size_bytes=10, pages=1,
        quality=IngestionQuality(), chunks=chunks, source_id=source_id, run_id=run_id,
    )
    return v, run_id


def _one(pool, sql, *params):
    with pool.connection() as conn:
        return conn.execute(sql, params).fetchone()


def test_commit_version_writes_version_chunks_and_run(db_pool):
    reg, store = DocumentRegistry(db_pool), LineageStore(db_pool)
    v, run_id = _commit(reg, store, _chunks(3))
    run = _one(db_pool, "SELECT status, document_version_id FROM ingestion_runs WHERE id = %s", run_id)
    assert run["status"] == "succeeded"
    assert run["document_version_id"] == v.id
    assert _one(db_pool, "SELECT count(*) AS n FROM chunks WHERE document_version_id = %s", v.id)["n"] == 3
    assert v.chunks == 3
    assert v.source_uri == "/x/.versions/abc.pdf"
    assert v.ingestion_run_id == str(run_id)


def test_commit_version_is_atomic(db_pool):
    reg, store = DocumentRegistry(db_pool), LineageStore(db_pool)
    with pytest.raises(psycopg.errors.UniqueViolation):
        _commit(reg, store, _chunks(2, dup=True))
    assert _one(db_pool, "SELECT count(*) AS n FROM document_versions")["n"] == 0
    assert _one(db_pool, "SELECT count(*) AS n FROM chunks")["n"] == 0
    assert _one(db_pool, "SELECT status FROM ingestion_runs")["status"] == "running"


def test_finish_run_failed_records_error(db_pool):
    store = LineageStore(db_pool)
    run_id = store.start_run("a.pdf", None)
    store.finish_run(run_id, "failed", error="boom")
    row = _one(db_pool, "SELECT status, error, finished_at FROM ingestion_runs WHERE id = %s", run_id)
    assert (row["status"], row["error"]) == ("failed", "boom")
    assert row["finished_at"] is not None


def test_upsert_source_is_idempotent(db_pool):
    store = LineageStore(db_pool)
    a = store.upsert_source("upload", "/x/1.pdf", "a.pdf")
    b = store.upsert_source("upload", "/x/1.pdf", "a.pdf")
    assert a == b


def test_history_exposes_source_and_run(db_pool):
    reg, store = DocumentRegistry(db_pool), LineageStore(db_pool)
    _, run_id = _commit(reg, store, _chunks(1))
    v = reg.history("a.pdf")[0]
    assert v.source_uri == "/x/.versions/abc.pdf"
    assert v.ingestion_run_id == str(run_id)

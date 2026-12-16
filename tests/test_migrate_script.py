"""SQLite -> PostgreSQL data migration and corpus re-ingestion."""

import importlib.util
import json
import sqlite3
from pathlib import Path

import pymupdf
import pytest

from src.application.ingestion_service import IngestionService
from src.models import DocumentChunk
from src.retrieval.bm25 import BM25Retriever
from src.retrieval.hybrid import HybridRetriever
from src.retrieval.local import LocalRetriever
from src.storage.document_registry import DocumentRegistry
from src.storage.file_archive import FileArchive
from src.storage.lineage_store import LineageStore
from src.vector_store.embedding import EmbeddingModel
from src.vector_store.qdrant_store import QdrantVectorStore

_spec = importlib.util.spec_from_file_location(
    "migrate_sqlite_to_postgres",
    Path(__file__).resolve().parents[1] / "scripts" / "migrate_sqlite_to_postgres.py",
)
migrate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migrate)

# Schemas exactly as the SQLite stores created them before PostgreSQL.
OLD_SESSIONS_SCHEMA = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')));
CREATE TABLE messages (id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant')), content TEXT NOT NULL,
    standalone_question TEXT, citations_json TEXT, reasoning_steps_json TEXT,
    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE);
"""
OLD_REGISTRY_SCHEMA = """
CREATE TABLE document_versions (id INTEGER PRIMARY KEY AUTOINCREMENT, doc_name TEXT NOT NULL,
    version INTEGER NOT NULL, sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL, status TEXT NOT NULL,
    pages INTEGER NOT NULL, chunks INTEGER NOT NULL, quality_json TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (doc_name, version));
"""


@pytest.fixture
def sessions_db(tmp_path):
    path = tmp_path / "chat_history.db"
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SESSIONS_SCHEMA)
    conn.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?)", [
        ("s1", "Máy bơm", "2026-11-01T10:00:00Z", "2026-11-01T10:05:00Z"),
        ("s2", "YOLO", "2026-11-02T09:00:00Z", "2026-11-02T09:01:00Z"),
    ])
    conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
        ("m1", "s1", "user", "áp suất?", None, None, None, "2026-11-01T10:00:00Z"),
        ("m2", "s1", "assistant", "10 bar", "áp suất tối đa?",
         json.dumps([{"doc_name": "a.pdf", "page_number": 2}]), json.dumps(["retrieve"]), "2026-11-01T10:00:00Z"),
        ("m3", "s2", "user", "yolo?", None, None, None, "2026-11-02T09:00:00Z"),
    ])
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def registry_db(tmp_path):
    path = tmp_path / "document_registry.db"
    conn = sqlite3.connect(path)
    conn.executescript(OLD_REGISTRY_SCHEMA)
    q = json.dumps({"pages_total": 3, "ocr_ratio": 0.0, "warnings": []})
    conn.executemany(
        "INSERT INTO document_versions (doc_name, version, sha256, size_bytes, status, pages, chunks, "
        "quality_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [("a.pdf", 1, "h1", 10, "superseded", 3, 5, q, "2026-11-01T10:00:00.123456+00:00"),
         ("a.pdf", 2, "h2", 12, "active", 3, 6, q, "2026-11-03T10:00:00.123456+00:00")],
    )
    conn.commit()
    conn.close()
    return path


def _count(pool, table):
    with pool.connection() as conn:
        return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


def test_migrate_sessions_idempotent(db_pool, sessions_db):
    first = migrate.migrate_sessions(sessions_db, db_pool)
    second = migrate.migrate_sessions(sessions_db, db_pool)
    assert first == {"sessions": (2, 2), "messages": (3, 3)}
    assert second == {"sessions": (2, 0), "messages": (3, 0)}
    from src.storage.session_store import SessionStore

    msgs = SessionStore(db_pool).get_messages("s1")
    assert [m["id"] for m in msgs] == ["m1", "m2"]
    assert msgs[1]["citations"] == [{"doc_name": "a.pdf", "page_number": 2}]
    assert msgs[1]["created_at"] == "2026-11-01T10:00:00Z"


def test_migrate_registry_idempotent(db_pool, registry_db):
    assert migrate.migrate_registry(registry_db, db_pool) == {"document_versions": (2, 2)}
    assert migrate.migrate_registry(registry_db, db_pool) == {"document_versions": (2, 0)}
    history = DocumentRegistry(db_pool).history("a.pdf")
    assert [(v.version, v.status) for v in history] == [(1, "superseded"), (2, "active")]
    assert history[0].created_at.startswith("2026-11-01T10:00:00.123456")


def test_missing_sqlite_files_are_skipped(db_pool, tmp_path):
    assert migrate.migrate_sessions(tmp_path / "nope.db", db_pool) == {}
    assert migrate.migrate_registry(tmp_path / "nope.db", db_pool) == {}


@pytest.fixture
def service(db_pool, tmp_path):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    embedder = EmbeddingModel("all-MiniLM-L6-v2")
    store = QdrantVectorStore(storage_path=":memory:", collection_name="m", vector_size=embedder.dimension)
    retriever = HybridRetriever(LocalRetriever(embedder, store), BM25Retriever())
    svc = IngestionService(
        retriever=retriever, embedding_model=embedder, registry=DocumentRegistry(db_pool),
        lineage=LineageStore(db_pool), archive=FileArchive(upload_dir),
    )
    return svc, upload_dir, store


def _pdf(path, text):
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 72), text)
    doc.save(path)
    doc.close()


def _versions(store):
    points, _ = store.client.scroll(collection_name="m", limit=100, with_payload=True)
    return sorted({(p.payload["doc_name"], p.payload["metadata"].get("doc_version")) for p in points},
                  key=str)


def test_reingest_skips_active_docs(db_pool, service):
    svc, upload_dir, store = service
    _pdf(upload_dir / "a.pdf", "Bom ly tam 10 bar.")
    _pdf(upload_dir / "b.pdf", "May nen khi.")
    # a.pdf is indexed the legacy way: chunks without doc_version, no registry row.
    svc._retriever.index_chunks([DocumentChunk(chunk_id="old", doc_name="a.pdf", page_number=1, text="cu")])

    assert migrate.reingest_uploads(svc, upload_dir) == {"reingested": 2, "skipped": 0, "failed": 0}
    assert _versions(store) == [("a.pdf", 1), ("b.pdf", 1)]
    assert _count(db_pool, "chunks") > 0
    assert migrate.reingest_uploads(svc, upload_dir) == {"reingested": 0, "skipped": 2, "failed": 0}


def test_reingest_failure_keeps_legacy_chunks(db_pool, service):
    svc, upload_dir, store = service
    (upload_dir / "bad.pdf").write_bytes(b"%PDF-1.4 broken")
    svc._retriever.index_chunks([DocumentChunk(chunk_id="old", doc_name="bad.pdf", page_number=1, text="cu")])
    assert migrate.reingest_uploads(svc, upload_dir) == {"reingested": 0, "skipped": 0, "failed": 1}
    assert _versions(store) == [("bad.pdf", None)]

"""Alembic migrations build the PostgreSQL schema and can be rolled back."""

import psycopg
import pytest

from src.storage.db import downgrade, run_migrations


def _tables(pool) -> set:
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        ).fetchall()
    return {r["table_name"] for r in rows}


def test_upgrade_creates_tables(db_pool):
    assert {"sessions", "messages", "document_versions"} <= _tables(db_pool)


def test_document_versions_rejects_unknown_status(db_pool):
    with pytest.raises(psycopg.errors.CheckViolation):
        with db_pool.connection() as conn:
            conn.execute(
                "INSERT INTO document_versions "
                "(doc_name, version, sha256, size_bytes, status, pages, chunks, quality) "
                "VALUES ('a.pdf', 1, 'x', 1, 'bogus', 1, 1, '{}')"
            )


def test_downgrade_then_upgrade_is_clean(db_url, db_pool):
    try:
        downgrade(db_url, "base")
        assert "sessions" not in _tables(db_pool)
    finally:
        run_migrations(db_url)
    assert "sessions" in _tables(db_pool)


def test_migration_0002_roundtrip(db_url, db_pool):
    try:
        downgrade(db_url, "0001_initial")
        assert "chunks" not in _tables(db_pool)
        assert "sessions" in _tables(db_pool)
    finally:
        run_migrations(db_url)
    assert {"sources", "ingestion_runs", "chunks", "answer_retrievals"} <= _tables(db_pool)

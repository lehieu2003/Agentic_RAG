"""PostgreSQL registry of document versions (content hash, lifecycle, quality).

One row per ingested version of a document. A re-upload of the same filename
with different content creates version N+1 and marks the previous row
``superseded``; deleting a document marks its active row ``deleted``. Rows are
never removed, so the table doubles as an audit trail of what was indexed when.
"""

from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from src.models import DocumentChunk, DocumentVersion, IngestionQuality, RegistrySummary

ACTIVE = "active"
SUPERSEDED = "superseded"
DELETED = "deleted"

# Version rows joined with their source, so lineage fields come back with every read.
_SELECT = (
    "SELECT dv.*, s.uri AS source_uri FROM document_versions dv "
    "LEFT JOIN sources s ON s.id = dv.source_id"
)


def _row_to_version(row: Dict[str, Any]) -> DocumentVersion:
    return DocumentVersion(
        doc_name=row["doc_name"],
        version=row["version"],
        sha256=row["sha256"],
        size_bytes=row["size_bytes"],
        status=row["status"],
        pages=row["pages"],
        chunks=row["chunks"],
        quality=IngestionQuality.model_validate(row["quality"]),
        created_at=row["created_at"].isoformat(),
        id=row["id"],
        source_uri=row.get("source_uri"),
        ingestion_run_id=str(row["ingestion_run_id"]) if row.get("ingestion_run_id") else None,
    )


INDEX_CHANGED_CHANNEL = "index_changed"


def notify_index_changed(conn, doc_name: str) -> None:
    """Tell listeners (the API's BM25) that ``doc_name`` changed.

    Sent inside the writer's transaction, so it is only delivered on commit.
    """
    conn.execute("SELECT pg_notify(%s, %s)", (INDEX_CHANGED_CHANNEL, doc_name))


class DocumentRegistry:
    """Thin data-access layer over the shared connection pool."""

    def __init__(self, pool: ConnectionPool) -> None:
        if not isinstance(pool, ConnectionPool):
            raise TypeError("DocumentRegistry needs a psycopg_pool.ConnectionPool")
        self._pool = pool

    def _fetch(self, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
        with self._pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    @contextmanager
    def document_lock(self, doc_name: str) -> Iterator[None]:
        """Serialize work on one document name across threads and processes.

        Session-level Postgres advisory lock on a dedicated connection outside
        the pool: the locked work borrows pool connections freely, so holding
        (or waiting for) the lock can never starve the pool. Closing the
        connection releases the lock even if the process dies.
        """
        conn = psycopg.connect(self._pool.conninfo, autocommit=True)
        try:
            conn.execute("SELECT pg_advisory_lock(hashtext(%s))", (doc_name,))
            yield
        finally:
            conn.close()

    @contextmanager
    def try_document_lock(self, doc_name: str) -> Iterator[bool]:
        """Like :meth:`document_lock` but never waits: yields False when another
        process holds the lock (i.e. is working on the document right now)."""
        conn = psycopg.connect(self._pool.conninfo, autocommit=True)
        try:
            got = conn.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS ok", (doc_name,)).fetchone()[0]
            yield bool(got)
        finally:
            conn.close()

    def active_versions(self) -> Dict[str, int]:
        """Active version number of every live document."""
        rows = self._fetch("SELECT doc_name, version FROM document_versions WHERE status = %s", (ACTIVE,))
        return {r["doc_name"]: r["version"] for r in rows}

    def next_version(self, doc_name: str) -> int:
        rows = self._fetch("SELECT MAX(version) AS v FROM document_versions WHERE doc_name = %s", (doc_name,))
        return (rows[0]["v"] or 0) + 1

    def latest_active(self, doc_name: str) -> Optional[DocumentVersion]:
        rows = self._fetch(
            _SELECT + " WHERE dv.doc_name = %s AND dv.status = %s ORDER BY dv.version DESC LIMIT 1",
            (doc_name, ACTIVE),
        )
        return _row_to_version(rows[0]) if rows else None

    def find_active_by_hash(self, sha256: str) -> Optional[DocumentVersion]:
        rows = self._fetch(
            _SELECT + " WHERE dv.sha256 = %s AND dv.status = %s ORDER BY dv.id LIMIT 1",
            (sha256, ACTIVE),
        )
        return _row_to_version(rows[0]) if rows else None

    def add_version(
        self,
        doc_name: str,
        version: int,
        sha256: str,
        size_bytes: int,
        pages: int,
        chunks: int,
        quality: IngestionQuality,
    ) -> DocumentVersion:
        """Insert a new active version and supersede earlier active ones atomically."""
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE document_versions SET status = %s WHERE doc_name = %s AND status = %s",
                (SUPERSEDED, doc_name, ACTIVE),
            )
            row = conn.execute(
                "INSERT INTO document_versions "
                "(doc_name, version, sha256, size_bytes, status, pages, chunks, quality) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
                (doc_name, version, sha256, size_bytes, ACTIVE, pages, chunks,
                 Jsonb(quality.model_dump(mode="json"))),
            ).fetchone()
        return _row_to_version(row)

    def commit_version(
        self,
        *,
        doc_name: str,
        version: int,
        sha256: str,
        size_bytes: int,
        pages: int,
        quality: IngestionQuality,
        chunks: List[DocumentChunk],
        source_id: int,
        run_id: UUID,
    ) -> DocumentVersion:
        """Record a fully indexed version in one transaction.

        Supersedes the active version, inserts the new version with its source
        and run, stores every chunk (text included) and marks the run succeeded.
        Any failure rolls the whole commit back.
        """
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE document_versions SET status = %s WHERE doc_name = %s AND status = %s",
                (SUPERSEDED, doc_name, ACTIVE),
            )
            row = conn.execute(
                "INSERT INTO document_versions (doc_name, version, sha256, size_bytes, status, pages, "
                "chunks, quality, source_id, ingestion_run_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (doc_name, version, sha256, size_bytes, ACTIVE, pages, len(chunks),
                 Jsonb(quality.model_dump(mode="json")), source_id, run_id),
            ).fetchone()
            version_id = row["id"]
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO chunks (document_version_id, chunk_id, page_number, chunk_index, "
                    "text, token_count) VALUES (%s, %s, %s, %s, %s, %s)",
                    [
                        (version_id, c.chunk_id, c.page_number,
                         int((c.metadata or {}).get("chunk_index", i)), c.text,
                         (c.metadata or {}).get("token_count"))
                        for i, c in enumerate(chunks)
                    ],
                )
            conn.execute(
                "UPDATE ingestion_runs SET status = 'succeeded', finished_at = clock_timestamp(), "
                "document_version_id = %s WHERE id = %s",
                (version_id, run_id),
            )
            notify_index_changed(conn, doc_name)
            full = conn.execute(_SELECT + " WHERE dv.id = %s", (version_id,)).fetchone()
        return _row_to_version(full)

    def mark_deleted(self, doc_name: str) -> int:
        with self._pool.connection() as conn:
            n = conn.execute(
                "UPDATE document_versions SET status = %s WHERE doc_name = %s AND status = %s",
                (DELETED, doc_name, ACTIVE),
            ).rowcount
            notify_index_changed(conn, doc_name)
            return n

    def history(self, doc_name: str) -> List[DocumentVersion]:
        rows = self._fetch(
            _SELECT + " WHERE dv.doc_name = %s ORDER BY dv.version", (doc_name,)
        )
        return [_row_to_version(r) for r in rows]

    def summary(self) -> RegistrySummary:
        """Aggregate health view over all *active* documents."""
        active = [
            _row_to_version(r)
            for r in self._fetch(_SELECT + " WHERE dv.status = %s", (ACTIVE,))
        ]
        counts: Dict[str, int] = {
            r["status"]: r["n"]
            for r in self._fetch("SELECT status, COUNT(*) AS n FROM document_versions GROUP BY status")
        }
        n = len(active)
        flagged = [v.doc_name for v in active if v.quality.warnings]

        def avg(values: List[float]) -> float:
            return round(sum(values) / len(values), 4) if values else 0.0

        return RegistrySummary(
            active_documents=n,
            superseded_versions=counts.get(SUPERSEDED, 0),
            deleted_versions=counts.get(DELETED, 0),
            total_chunks=sum(v.chunks for v in active),
            total_pages=sum(v.pages for v in active),
            avg_ocr_ratio=avg([v.quality.ocr_ratio for v in active]),
            avg_duplicate_chunk_ratio=avg([v.quality.duplicate_chunk_ratio for v in active]),
            documents_with_warnings=flagged,
        )

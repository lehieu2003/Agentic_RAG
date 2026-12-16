"""PostgreSQL registry of document versions (content hash, lifecycle, quality).

One row per ingested version of a document. A re-upload of the same filename
with different content creates version N+1 and marks the previous row
``superseded``; deleting a document marks its active row ``deleted``. Rows are
never removed, so the table doubles as an audit trail of what was indexed when.
"""

from typing import Any, Dict, List, Optional

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from src.models import DocumentVersion, IngestionQuality, RegistrySummary

ACTIVE = "active"
SUPERSEDED = "superseded"
DELETED = "deleted"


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
    )


class DocumentRegistry:
    """Thin data-access layer over the shared connection pool."""

    def __init__(self, pool: ConnectionPool) -> None:
        if not isinstance(pool, ConnectionPool):
            raise TypeError("DocumentRegistry needs a psycopg_pool.ConnectionPool")
        self._pool = pool

    def _fetch(self, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
        with self._pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    def next_version(self, doc_name: str) -> int:
        rows = self._fetch("SELECT MAX(version) AS v FROM document_versions WHERE doc_name = %s", (doc_name,))
        return (rows[0]["v"] or 0) + 1

    def latest_active(self, doc_name: str) -> Optional[DocumentVersion]:
        rows = self._fetch(
            "SELECT * FROM document_versions WHERE doc_name = %s AND status = %s "
            "ORDER BY version DESC LIMIT 1",
            (doc_name, ACTIVE),
        )
        return _row_to_version(rows[0]) if rows else None

    def find_active_by_hash(self, sha256: str) -> Optional[DocumentVersion]:
        rows = self._fetch(
            "SELECT * FROM document_versions WHERE sha256 = %s AND status = %s ORDER BY id LIMIT 1",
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

    def mark_deleted(self, doc_name: str) -> int:
        with self._pool.connection() as conn:
            return conn.execute(
                "UPDATE document_versions SET status = %s WHERE doc_name = %s AND status = %s",
                (DELETED, doc_name, ACTIVE),
            ).rowcount

    def history(self, doc_name: str) -> List[DocumentVersion]:
        rows = self._fetch(
            "SELECT * FROM document_versions WHERE doc_name = %s ORDER BY version", (doc_name,)
        )
        return [_row_to_version(r) for r in rows]

    def summary(self) -> RegistrySummary:
        """Aggregate health view over all *active* documents."""
        active = [
            _row_to_version(r)
            for r in self._fetch("SELECT * FROM document_versions WHERE status = %s", (ACTIVE,))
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

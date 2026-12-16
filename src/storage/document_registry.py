"""SQLite registry of document versions (content hash, lifecycle, quality).

One row per ingested version of a document. A re-upload of the same filename
with different content creates version N+1 and marks the previous row
``superseded``; deleting a document marks its active row ``deleted``. Rows are
never removed, so the table doubles as an audit trail of what was indexed when.
"""

from datetime import datetime, timezone
import sqlite3
from typing import Dict, List, Optional

from src.models import DocumentVersion, IngestionQuality, RegistrySummary

ACTIVE = "active"
SUPERSEDED = "superseded"
DELETED = "deleted"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS document_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_name TEXT NOT NULL,
    version INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    status TEXT NOT NULL,
    pages INTEGER NOT NULL,
    chunks INTEGER NOT NULL,
    quality_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (doc_name, version)
);
CREATE INDEX IF NOT EXISTS idx_docver_sha ON document_versions (sha256, status);
CREATE INDEX IF NOT EXISTS idx_docver_name ON document_versions (doc_name, status);
"""


def _row_to_version(row: sqlite3.Row) -> DocumentVersion:
    return DocumentVersion(
        doc_name=row["doc_name"],
        version=row["version"],
        sha256=row["sha256"],
        size_bytes=row["size_bytes"],
        status=row["status"],
        pages=row["pages"],
        chunks=row["chunks"],
        quality=IngestionQuality.model_validate_json(row["quality_json"]),
        created_at=row["created_at"],
    )


class DocumentRegistry:
    """Thin data-access layer; a fresh connection per call keeps it thread-safe."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            from pathlib import Path

            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _fetch(self, sql: str, params: tuple = ()) -> List[sqlite3.Row]:
        conn = self._connect()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def next_version(self, doc_name: str) -> int:
        rows = self._fetch("SELECT MAX(version) AS v FROM document_versions WHERE doc_name = ?", (doc_name,))
        return (rows[0]["v"] or 0) + 1

    def latest_active(self, doc_name: str) -> Optional[DocumentVersion]:
        rows = self._fetch(
            "SELECT * FROM document_versions WHERE doc_name = ? AND status = ? ORDER BY version DESC LIMIT 1",
            (doc_name, ACTIVE),
        )
        return _row_to_version(rows[0]) if rows else None

    def find_active_by_hash(self, sha256: str) -> Optional[DocumentVersion]:
        rows = self._fetch(
            "SELECT * FROM document_versions WHERE sha256 = ? AND status = ? ORDER BY id LIMIT 1",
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
        created_at = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "UPDATE document_versions SET status = ? WHERE doc_name = ? AND status = ?",
                    (SUPERSEDED, doc_name, ACTIVE),
                )
                conn.execute(
                    "INSERT INTO document_versions "
                    "(doc_name, version, sha256, size_bytes, status, pages, chunks, quality_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (doc_name, version, sha256, size_bytes, ACTIVE, pages, chunks,
                     quality.model_dump_json(), created_at),
                )
        finally:
            conn.close()
        return DocumentVersion(
            doc_name=doc_name, version=version, sha256=sha256, size_bytes=size_bytes,
            status=ACTIVE, pages=pages, chunks=chunks, quality=quality, created_at=created_at,
        )

    def mark_deleted(self, doc_name: str) -> int:
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE document_versions SET status = ? WHERE doc_name = ? AND status = ?",
                    (DELETED, doc_name, ACTIVE),
                )
                return cur.rowcount
        finally:
            conn.close()

    def history(self, doc_name: str) -> List[DocumentVersion]:
        rows = self._fetch(
            "SELECT * FROM document_versions WHERE doc_name = ? ORDER BY version", (doc_name,)
        )
        return [_row_to_version(r) for r in rows]

    def summary(self) -> RegistrySummary:
        """Aggregate health view over all *active* documents."""
        active = [
            _row_to_version(r)
            for r in self._fetch("SELECT * FROM document_versions WHERE status = ?", (ACTIVE,))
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

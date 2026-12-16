"""Lineage records: where documents came from and how each ingestion run went.

Version and chunk rows are written by :meth:`DocumentRegistry.commit_version`;
this store owns sources and ingestion runs, and answers lineage queries.
"""

from typing import Literal, Optional
import uuid

from psycopg_pool import ConnectionPool

RunStatus = Literal["succeeded", "failed", "skipped"]


class LineageStore:
    """Data access for ``sources`` and ``ingestion_runs``."""

    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def upsert_source(self, source_type: str, uri: str, original_name: Optional[str]) -> int:
        """Return the id of the (source_type, uri) source, creating it if needed."""
        with self._pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO sources (source_type, uri, original_name) VALUES (%s, %s, %s) "
                "ON CONFLICT (source_type, uri) DO UPDATE SET original_name = "
                "COALESCE(sources.original_name, excluded.original_name) RETURNING id",
                (source_type, uri, original_name),
            ).fetchone()
        return row["id"]

    def start_run(self, doc_name: str, source_id: Optional[int]) -> uuid.UUID:
        """Open an ingestion run in status ``running``."""
        run_id = uuid.uuid4()
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO ingestion_runs (id, source_id, doc_name, status) VALUES (%s, %s, %s, 'running')",
                (run_id, source_id, doc_name),
            )
        return run_id

    def finish_run(
        self,
        run_id: uuid.UUID,
        status: RunStatus,
        error: Optional[str] = None,
        document_version_id: Optional[int] = None,
    ) -> None:
        """Close a run with its final status."""
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE ingestion_runs SET status = %s, error = %s, finished_at = clock_timestamp(), "
                "document_version_id = COALESCE(%s, document_version_id) WHERE id = %s",
                (status, error, document_version_id, run_id),
            )

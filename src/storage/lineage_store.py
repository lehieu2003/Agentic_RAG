"""Lineage records: where documents came from and how each ingestion run went.

Version and chunk rows are written by :meth:`DocumentRegistry.commit_version`;
this store owns sources and ingestion runs, and answers lineage queries.
"""

from typing import Literal, Optional
import uuid

from psycopg_pool import ConnectionPool

from src.models import (
    IngestionQuality,
    LineageChunk,
    MessageLineage,
    VersionUsage,
    VersionUsagesResponse,
)
from src.storage.db import iso_z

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

    def start_run(
        self, doc_name: str, source_id: Optional[int], sync_job_id: Optional[uuid.UUID] = None
    ) -> uuid.UUID:
        """Open an ingestion run in status ``running`` (linked to a sync job when given)."""
        run_id = uuid.uuid4()
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO ingestion_runs (id, source_id, doc_name, status, sync_job_id) "
                "VALUES (%s, %s, %s, 'running', %s)",
                (run_id, source_id, doc_name, sync_job_id),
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

    def running_doc_names(self) -> set:
        """Documents with an ingestion run still marked ``running``."""
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT DISTINCT doc_name FROM ingestion_runs WHERE status = 'running'").fetchall()
        return {r["doc_name"] for r in rows}

    def fail_stale_runs(
        self, doc_name: str, reason: str = "interrupted: process stopped before the run finished"
    ) -> int:
        """Mark ``doc_name``'s ``running`` runs failed.

        Only call while holding the document's lock: a running run of a
        document nobody has locked belongs to a process that died.
        """
        with self._pool.connection() as conn:
            return conn.execute(
                "UPDATE ingestion_runs SET status = 'failed', error = %s, finished_at = clock_timestamp() "
                "WHERE status = 'running' AND doc_name = %s",
                (reason, doc_name),
            ).rowcount

    # ------------------------------------------------------------------ #
    # Lineage queries
    # ------------------------------------------------------------------ #
    def message_lineage(self, message_id: str) -> Optional[MessageLineage]:
        """Trace an assistant answer back to chunks, versions and sources.

        Returns None for unknown ids and for user messages.
        """
        with self._pool.connection() as conn:
            msg = conn.execute(
                "SELECT id, session_id, content, created_at, lineage_recorded FROM messages "
                "WHERE id = %s AND role = 'assistant'",
                (message_id,),
            ).fetchone()
            if msg is None:
                return None
            rows = conn.execute(
                """
                SELECT ar.rank, ar.score, ar.cited, ar.chunk_id, ar.page_number,
                       ar.doc_name, ar.doc_version,
                       c.text, dv.sha256, dv.quality, dv.created_at AS ingested_at,
                       dv.ingestion_run_id, s.source_type, s.uri AS source_uri, s.original_name,
                       ir.sync_job_id, cn.name AS connector
                FROM answer_retrievals ar
                LEFT JOIN chunks c ON c.id = ar.chunk_row_id
                LEFT JOIN document_versions dv ON dv.id = c.document_version_id
                LEFT JOIN sources s ON s.id = dv.source_id
                LEFT JOIN ingestion_runs ir ON ir.id = dv.ingestion_run_id
                LEFT JOIN sync_jobs sj ON sj.id = ir.sync_job_id
                LEFT JOIN connectors cn ON cn.id = sj.connector_id
                WHERE ar.message_id = %s
                ORDER BY ar.rank
                """,
                (message_id,),
            ).fetchall()
        return MessageLineage(
            message_id=msg["id"],
            session_id=msg["session_id"],
            created_at=iso_z(msg["created_at"]),
            answer=msg["content"],
            lineage_available=msg["lineage_recorded"],
            chunks=[
                LineageChunk(
                    rank=r["rank"], score=r["score"], cited=r["cited"], chunk_id=r["chunk_id"],
                    page_number=r["page_number"], text=r["text"], doc_name=r["doc_name"],
                    doc_version=r["doc_version"], sha256=r["sha256"],
                    quality=IngestionQuality.model_validate(r["quality"]) if r["quality"] else None,
                    ingested_at=r["ingested_at"].isoformat() if r["ingested_at"] else None,
                    ingestion_run_id=str(r["ingestion_run_id"]) if r["ingestion_run_id"] else None,
                    source_type=r["source_type"], source_uri=r["source_uri"],
                    original_name=r["original_name"],
                    sync_job_id=str(r["sync_job_id"]) if r["sync_job_id"] else None,
                    connector=r["connector"],
                )
                for r in rows
            ],
        )

    def version_usages(
        self, doc_name: str, version: int, limit: int, offset: int
    ) -> Optional[VersionUsagesResponse]:
        """Answers that used one document version, newest first; None if no such version."""
        with self._pool.connection() as conn:
            dv = conn.execute(
                "SELECT id FROM document_versions WHERE doc_name = %s AND version = %s",
                (doc_name, version),
            ).fetchone()
            if dv is None:
                return None
            usage_sql = """
                FROM answer_retrievals ar
                JOIN chunks c ON c.id = ar.chunk_row_id
                JOIN messages m ON m.id = ar.message_id
                WHERE c.document_version_id = %s
            """
            total = conn.execute(
                "SELECT count(DISTINCT ar.message_id) AS n " + usage_sql, (dv["id"],)
            ).fetchone()["n"]
            rows = conn.execute(
                "SELECT m.id, m.session_id, m.created_at, m.standalone_question, "
                "count(*) AS chunks_used, bool_or(ar.cited) AS cited "
                + usage_sql
                + " GROUP BY m.id, m.session_id, m.created_at, m.standalone_question, m.seq "
                "ORDER BY m.created_at DESC, m.seq DESC LIMIT %s OFFSET %s",
                (dv["id"], limit, offset),
            ).fetchall()
        return VersionUsagesResponse(
            doc_name=doc_name,
            version=version,
            total=total,
            items=[
                VersionUsage(
                    message_id=r["id"], session_id=r["session_id"], created_at=iso_z(r["created_at"]),
                    question=(r["standalone_question"] or "")[:200] or None,
                    chunks_used=r["chunks_used"], cited=r["cited"],
                )
                for r in rows
            ],
        )

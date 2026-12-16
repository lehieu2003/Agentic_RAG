"""PostgreSQL store for connectors, their item state and the sync job queue.

The queue is a table: workers claim jobs with ``FOR UPDATE SKIP LOCKED`` and a
partial unique index keeps at most one queued/running job per connector, so
enqueueing (manual or scheduled) is race-free without a separate broker.
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional, Tuple

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from src.domain.exceptions import ConflictError, NotFoundError
from src.models import Connector, ConnectorItem, SyncJob
from src.storage.db import iso_z

_CONNECTOR_COLS = "id, name, kind, config, schedule_minutes, enabled, created_at, last_synced_at"
_JOB_COLS = (
    "id, connector_id, kind, trigger, retry_failed, status, counts, error, worker_id, "
    "queued_at, started_at, finished_at, heartbeat_at"
)
_ITEM_FIELDS = ("fingerprint", "attempted_fingerprint", "sha256", "status", "last_error")


def _ts(value) -> Optional[str]:
    return iso_z(value) if value is not None else None


def _connector(row: Dict[str, Any]) -> Connector:
    return Connector(
        id=row["id"], name=row["name"], kind=row["kind"], config=row["config"] or {},
        schedule_minutes=row["schedule_minutes"], enabled=row["enabled"],
        created_at=iso_z(row["created_at"]), last_synced_at=_ts(row["last_synced_at"]),
    )


def _job(row: Dict[str, Any]) -> SyncJob:
    return SyncJob(
        id=row["id"], connector_id=row["connector_id"], kind=row["kind"], trigger=row["trigger"],
        retry_failed=row["retry_failed"], status=row["status"], counts=row["counts"] or {},
        error=row["error"], worker_id=row["worker_id"], queued_at=iso_z(row["queued_at"]),
        started_at=_ts(row["started_at"]), finished_at=_ts(row["finished_at"]),
        heartbeat_at=_ts(row["heartbeat_at"]),
    )


class ConnectorStore:
    """Connectors, ``connector_items`` and ``sync_jobs``."""

    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    # ------------------------------------------------------------------ #
    # Connectors
    # ------------------------------------------------------------------ #
    def create(
        self,
        name: str,
        kind: str,
        config: Dict[str, Any],
        schedule_minutes: Optional[int],
        enabled: bool = True,
    ) -> Connector:
        try:
            with self._pool.connection() as conn:
                row = conn.execute(
                    f"INSERT INTO connectors (name, kind, config, schedule_minutes, enabled) "
                    f"VALUES (%s, %s, %s, %s, %s) RETURNING {_CONNECTOR_COLS}",
                    (name, kind, Jsonb(config), schedule_minutes, enabled),
                ).fetchone()
        except psycopg.errors.UniqueViolation as e:
            raise ConflictError(f"A connector named '{name}' already exists.") from e
        return _connector(row)

    def get(self, connector_id: int) -> Optional[Connector]:
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_CONNECTOR_COLS} FROM connectors WHERE id = %s AND deleted_at IS NULL",
                (connector_id,),
            ).fetchone()
        return _connector(row) if row else None

    def get_any(self, connector_id: int) -> Optional[Connector]:
        """Like :meth:`get` but also returns a soft-deleted connector (for job history)."""
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_CONNECTOR_COLS} FROM connectors WHERE id = %s", (connector_id,)
            ).fetchone()
        return _connector(row) if row else None

    def list(self) -> List[Connector]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_CONNECTOR_COLS} FROM connectors WHERE deleted_at IS NULL ORDER BY name"
            ).fetchall()
        return [_connector(r) for r in rows]

    def update(
        self,
        connector_id: int,
        *,
        enabled: Optional[bool] = None,
        schedule_minutes: Optional[int] = None,
        clear_schedule: bool = False,
        config_patch: Optional[Dict[str, Any]] = None,
    ) -> Connector:
        sets, params = [], []
        if enabled is not None:
            sets.append("enabled = %s")
            params.append(enabled)
        if clear_schedule:
            sets.append("schedule_minutes = NULL")
        elif schedule_minutes is not None:
            sets.append("schedule_minutes = %s")
            params.append(schedule_minutes)
        if config_patch:
            sets.append("config = config || %s")
            params.append(Jsonb(config_patch))
        if sets:
            with self._pool.connection() as conn:
                conn.execute(
                    f"UPDATE connectors SET {', '.join(sets)} WHERE id = %s AND deleted_at IS NULL",
                    (*params, connector_id),
                )
        connector = self.get(connector_id)
        if connector is None:
            raise NotFoundError("Connector not found")
        return connector

    def soft_delete(self, connector_id: int) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE connectors SET deleted_at = clock_timestamp(), enabled = false "
                "WHERE id = %s AND deleted_at IS NULL",
                (connector_id,),
            )

    def mark_synced(self, connector_id: int) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE connectors SET last_synced_at = clock_timestamp() WHERE id = %s", (connector_id,)
            )

    # ------------------------------------------------------------------ #
    # Item state
    # ------------------------------------------------------------------ #
    def items(self, connector_id: int) -> Dict[str, ConnectorItem]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT connector_id, item_key, doc_name, fingerprint, attempted_fingerprint, sha256, "
                "status, last_error FROM connector_items WHERE connector_id = %s",
                (connector_id,),
            ).fetchall()
        return {r["item_key"]: ConnectorItem(**r) for r in rows}

    def upsert_item(self, connector_id: int, item_key: str, doc_name: str, **fields: Any) -> None:
        """Insert or update an item; only the given fields change, ``last_seen_at`` always moves."""
        unknown = set(fields) - set(_ITEM_FIELDS)
        if unknown:
            raise ValueError(f"Unknown item fields: {sorted(unknown)}")
        status = fields.get("status", "active")
        cols = ["connector_id", "item_key", "doc_name", "status"] + [f for f in fields if f != "status"]
        values = [connector_id, item_key, doc_name, status] + [fields[f] for f in fields if f != "status"]
        updates = ", ".join(f"{f} = excluded.{f}" for f in fields)
        updates = (updates + ", " if updates else "") + "last_seen_at = clock_timestamp()"
        with self._pool.connection() as conn:
            conn.execute(
                f"INSERT INTO connector_items ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                f"ON CONFLICT (connector_id, item_key) DO UPDATE SET {updates}",
                values,
            )

    def owner_of(self, doc_name: str) -> Optional[str]:
        """Name of the live connector managing ``doc_name``, if any."""
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT c.name FROM connector_items i JOIN connectors c ON c.id = i.connector_id "
                "WHERE i.doc_name = %s AND i.status IN ('active', 'failed') AND c.deleted_at IS NULL",
                (doc_name,),
            ).fetchone()
        return row["name"] if row else None

    def connector_doc_names(self) -> Dict[str, str]:
        """``doc_name -> connector name`` for every document a live connector manages."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT i.doc_name, c.name FROM connector_items i JOIN connectors c ON c.id = i.connector_id "
                "WHERE i.status IN ('active', 'failed') AND c.deleted_at IS NULL"
            ).fetchall()
        return {r["doc_name"]: r["name"] for r in rows}

    # ------------------------------------------------------------------ #
    # Job queue
    # ------------------------------------------------------------------ #
    def enqueue(self, connector_id: int, kind: str, trigger: str, retry_failed: bool) -> Optional[SyncJob]:
        """Queue a job; ``None`` when the connector already has a queued/running job."""
        with self._pool.connection() as conn:
            row = conn.execute(
                f"INSERT INTO sync_jobs (id, connector_id, kind, trigger, retry_failed, status) "
                f"VALUES (%s, %s, %s, %s, %s, 'queued') "
                f"ON CONFLICT (connector_id) WHERE status IN ('queued', 'running') DO NOTHING "
                f"RETURNING {_JOB_COLS}",
                (uuid.uuid4(), connector_id, kind, trigger, retry_failed),
            ).fetchone()
        return _job(row) if row else None

    def enqueue_due(self) -> int:
        """Queue scheduled syncs for enabled connectors whose interval has elapsed."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                INSERT INTO sync_jobs (id, connector_id, kind, trigger, retry_failed, status)
                SELECT gen_random_uuid(), c.id, 'sync', 'schedule', false, 'queued'
                FROM connectors c
                WHERE c.deleted_at IS NULL AND c.enabled AND c.schedule_minutes IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM sync_jobs j
                      WHERE j.connector_id = c.id
                        AND (j.status IN ('queued', 'running')
                             OR j.finished_at > now() - make_interval(mins => c.schedule_minutes))
                  )
                ON CONFLICT (connector_id) WHERE status IN ('queued', 'running') DO NOTHING
                RETURNING id
                """
            ).fetchall()
        return len(rows)

    def claim(self, worker_id: str) -> Optional[SyncJob]:
        """Take the oldest queued job; concurrent workers never get the same one."""
        with self._pool.connection() as conn:
            row = conn.execute(
                f"""
                UPDATE sync_jobs SET status = 'running', worker_id = %s,
                       started_at = clock_timestamp(), heartbeat_at = clock_timestamp()
                WHERE id = (
                    SELECT id FROM sync_jobs WHERE status = 'queued'
                    ORDER BY queued_at FOR UPDATE SKIP LOCKED LIMIT 1
                )
                RETURNING {_JOB_COLS}
                """,
                (worker_id,),
            ).fetchone()
        return _job(row) if row else None

    def heartbeat(self, job_id: uuid.UUID) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE sync_jobs SET heartbeat_at = clock_timestamp() WHERE id = %s AND status = 'running'",
                (job_id,),
            )

    def finish(self, job_id: uuid.UUID, status: str, counts: Dict[str, int], error: Optional[str] = None) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE sync_jobs SET status = %s, counts = %s, error = %s, finished_at = clock_timestamp() "
                "WHERE id = %s",
                (status, Jsonb(counts), error, job_id),
            )

    def fail_stale(self, older_than_s: int = 300) -> int:
        """Fail running jobs whose worker stopped heartbeating."""
        with self._pool.connection() as conn:
            return conn.execute(
                "UPDATE sync_jobs SET status = 'failed', finished_at = clock_timestamp(), "
                "error = 'worker lost: no heartbeat for ' || %s || ' s' "
                "WHERE status = 'running' AND heartbeat_at < now() - make_interval(secs => %s)",
                (older_than_s, older_than_s),
            ).rowcount

    def fail_running_of(self, worker_id: str, reason: str) -> int:
        """Fail jobs still marked running by ``worker_id`` (its previous life was interrupted)."""
        with self._pool.connection() as conn:
            return conn.execute(
                "UPDATE sync_jobs SET status = 'failed', finished_at = clock_timestamp(), error = %s "
                "WHERE status = 'running' AND worker_id = %s",
                (reason, worker_id),
            ).rowcount

    def job(self, job_id: uuid.UUID) -> Optional[SyncJob]:
        with self._pool.connection() as conn:
            row = conn.execute(f"SELECT {_JOB_COLS} FROM sync_jobs WHERE id = %s", (job_id,)).fetchone()
        return _job(row) if row else None

    def last_job(self, connector_id: int) -> Optional[SyncJob]:
        jobs, _ = self.jobs(connector_id, 1, 0)
        return jobs[0] if jobs else None

    def jobs(self, connector_id: int, limit: int, offset: int) -> Tuple[List[SyncJob], int]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_JOB_COLS}, count(*) OVER () AS total FROM sync_jobs WHERE connector_id = %s "
                f"ORDER BY queued_at DESC LIMIT %s OFFSET %s",
                (connector_id, limit, offset),
            ).fetchall()
            if rows:
                return [_job(r) for r in rows], rows[0]["total"]
            total = conn.execute(
                "SELECT count(*) AS n FROM sync_jobs WHERE connector_id = %s", (connector_id,)
            ).fetchone()["n"]
        return [], total

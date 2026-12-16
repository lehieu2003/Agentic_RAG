"""Connector use-cases behind the HTTP API (declare sources, queue work, read status).

Heavy work (listing a whole source, fetching, embedding, deleting documents)
runs in the worker; the API only validates and queues.
"""

from __future__ import annotations

from typing import Any, Dict, List
from uuid import UUID

from src.connectors.base import validate_name
from src.connectors.registry import IDENTITY_FIELDS, build_connector
from src.domain.exceptions import ConflictError, InvalidConnectorError, NotFoundError
from src.models import (
    Connector, ConnectorCreate, ConnectorOut, ConnectorUpdate, SyncJob, SyncJobList,
)
from src.storage.connector_store import ConnectorStore

_COMMON_KEYS = {"allow_empty"}
_ALLOWED_KEYS: Dict[str, set] = {
    "folder": {"path"},
    "s3": {"bucket", "prefix", "endpoint_url", "credentials_env", "region"},
    "web": {"sitemap_url", "urls", "max_pages", "min_interval_s", "user_agent"},
}


def _check_keys(kind: str, config: Dict[str, Any]) -> None:
    unknown = set(config) - _ALLOWED_KEYS[kind] - _COMMON_KEYS
    if unknown:
        raise InvalidConnectorError(
            f"Unknown config field(s) for {kind}: {', '.join(sorted(unknown))}. "
            "Credentials are never stored: put them in environment variables named by 'credentials_env'."
        )


class ConnectorService:
    def __init__(self, store: ConnectorStore) -> None:
        self._store = store

    def _get(self, connector_id: int) -> Connector:
        connector = self._store.get(connector_id)
        if connector is None:
            raise NotFoundError("Connector not found")
        return connector

    def _out(self, connector: Connector, **extra: Any) -> ConnectorOut:
        return ConnectorOut(**connector.model_dump(), last_job=self._store.last_job(connector.id), **extra)

    def create(self, payload: ConnectorCreate) -> ConnectorOut:
        try:
            validate_name(payload.name)
        except ValueError as e:
            raise InvalidConnectorError(str(e)) from e
        _check_keys(payload.kind, payload.config)
        probe = Connector(id=0, name=payload.name, kind=payload.kind, config=payload.config, created_at="")
        try:
            item_count = sum(1 for _ in build_connector(probe).list_items())
        except Exception as e:
            raise InvalidConnectorError(f"Source check failed: {e}") from e
        connector = self._store.create(payload.name, payload.kind, payload.config,
                                       payload.schedule_minutes, payload.enabled)
        return self._out(connector, item_count=item_count)

    def list(self) -> List[ConnectorOut]:
        return [self._out(c) for c in self._store.list()]

    def update(self, connector_id: int, patch: ConnectorUpdate) -> ConnectorOut:
        connector = self._get(connector_id)
        fields = patch.model_fields_set
        config = patch.config or {}
        frozen = set(config) & IDENTITY_FIELDS[connector.kind]
        if frozen:
            raise InvalidConnectorError(
                f"{', '.join(sorted(frozen))} define which documents the connector holds and cannot be "
                "changed: delete and recreate the connector instead."
            )
        _check_keys(connector.kind, config)
        updated = self._store.update(
            connector_id,
            enabled=patch.enabled if "enabled" in fields else None,
            schedule_minutes=patch.schedule_minutes if "schedule_minutes" in fields else None,
            clear_schedule="schedule_minutes" in fields and patch.schedule_minutes is None,
            config_patch=config or None,
        )
        return self._out(updated)

    def sync_now(self, connector_id: int) -> SyncJob:
        connector = self._get(connector_id)
        if not connector.enabled:
            raise ConflictError("Connector is disabled; enable it before syncing.")
        job = self._store.enqueue(connector_id, "sync", "manual", retry_failed=True)
        if job is None:
            raise ConflictError("A job for this connector is already queued or running.")
        return job

    def delete(self, connector_id: int) -> SyncJob:
        self._get(connector_id)
        job = self._store.enqueue(connector_id, "delete", "manual", retry_failed=False)
        if job is None:
            raise ConflictError("A job for this connector is queued or running; try again when it finishes.")
        return job

    def jobs(self, connector_id: int, limit: int, offset: int) -> SyncJobList:
        if self._store.get_any(connector_id) is None:
            raise NotFoundError("Connector not found")
        items, total = self._store.jobs(connector_id, limit, offset)
        return SyncJobList(items=items, total=total)

    def job(self, job_id: UUID) -> SyncJob:
        job = self._store.job(job_id)
        if job is None:
            raise NotFoundError("Sync job not found")
        return job

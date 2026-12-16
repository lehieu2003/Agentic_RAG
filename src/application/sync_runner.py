"""Incremental sync of one connector: fetch and re-ingest only what changed.

Per job:
1. List the source. A listing error, or an empty listing while the connector
   still has documents (unless ``allow_empty``), fails the job before anything
   is touched: a flaky source must never wipe the index.
2. For each item: unchanged fingerprint -> nothing downloaded; otherwise fetch,
   hash and, if the bytes really changed, ingest a new version through the
   failure-safe path. Known-bad items are not retried until they change or
   the job asks for it (``retry_failed``); unsupported file types are skipped.
3. Items that disappeared from the source are removed from the index.
"""

from __future__ import annotations

import hashlib
import logging
import tempfile
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from src.application.ingestion_service import SUPPORTED_EXTENSIONS, IngestionService
from src.connectors.base import doc_name_for
from src.connectors.registry import build_connector
from src.lineage.openlineage_emitter import LineageEmitter, NullEmitter
from src.models import Connector, ConnectorItem, SyncJob
from src.storage.connector_store import ConnectorStore

logger = logging.getLogger(__name__)

COUNT_KEYS = ("added", "updated", "unchanged", "deleted", "failed", "skipped")
_LIVE = ("active", "failed")


class SyncError(Exception):
    """The job failed as a whole (nothing was deleted)."""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def describe_source(connector: Connector) -> str:
    cfg = connector.config or {}
    if connector.kind == "folder":
        return f"file:///sources/{cfg.get('path', '')}"
    if connector.kind == "s3":
        return f"s3://{cfg.get('bucket', '')}/{cfg.get('prefix', '')}"
    return cfg.get("sitemap_url") or ",".join(cfg.get("urls", []))


def _safe_doc_name(connector_name: str, key: str) -> Optional[str]:
    try:
        return doc_name_for(connector_name, key)
    except ValueError:
        return None


def _doc_owners(connector_name: str, listed, known: Dict[str, ConnectorItem]) -> Dict[str, str]:
    """``doc_name -> item key`` that may use it when several keys map to one name.

    ``a__b.txt`` and ``a/b.txt`` (or NFC/NFD twins) produce the same doc_name; letting both
    through would make them overwrite each other. The key that already owns the document
    wins, otherwise the smallest key, so the choice is stable across syncs.
    """
    def rank(item):
        prev = known.get(item.key)
        return (prev is None or prev.status == "deleted", item.key)

    owners: Dict[str, str] = {}
    for item in sorted(listed, key=rank):
        doc = _safe_doc_name(connector_name, item.key)
        if doc is not None:
            owners.setdefault(doc, item.key)
    return owners


class SyncRunner:
    def __init__(
        self,
        store: ConnectorStore,
        ingestion: IngestionService,
        emitter: LineageEmitter = None,
        build: Callable = build_connector,
    ) -> None:
        self._store = store
        self._ingestion = ingestion
        self._emitter = emitter or NullEmitter()
        self._build = build

    # ------------------------------------------------------------------ #
    def run(self, job: SyncJob) -> Tuple[str, Dict[str, int]]:
        """Run a job; returns ``(status, counts)`` or raises :class:`SyncError`."""
        if job.kind == "delete":
            return self.delete_connector(job)
        connector = self._store.get_any(job.connector_id)
        if connector is None:
            raise SyncError("connector not found")
        source_uri = describe_source(connector)
        self._emitter.sync_started(job.id, connector.name, source_uri)
        try:
            status, counts = self._sync(job, connector)
        except SyncError as e:
            self._emitter.sync_failed(job.id, connector.name, source_uri, str(e))
            raise
        except Exception as e:
            self._emitter.sync_failed(job.id, connector.name, source_uri, str(e))
            raise SyncError(str(e)) from e
        self._store.mark_synced(connector.id)
        self._emitter.sync_completed(job.id, connector.name, source_uri, counts)
        return status, counts

    def _sync(self, job: SyncJob, connector: Connector) -> Tuple[str, Dict[str, int]]:
        counts = dict.fromkeys(COUNT_KEYS, 0)
        impl = self._build(connector)
        try:
            listed = list(impl.list_items())
        except Exception as e:
            raise SyncError(f"listing failed: {e}") from e

        known = self._store.items(connector.id)
        # Items whose last update failed still have a live version: count them too.
        has_docs = any(i.status in _LIVE for i in known.values())
        if not listed and has_docs and not (connector.config or {}).get("allow_empty"):
            raise SyncError("source returned 0 items while it has indexed documents; "
                            "set allow_empty to accept an empty source")

        live_docs = set(self._ingestion._registry().active_versions())
        parent = (job.id, f"sync_{connector.name}")
        owners = _doc_owners(connector.name, listed, known)
        with tempfile.TemporaryDirectory(prefix="rag_sync_") as tmp:
            for n, item in enumerate(listed):
                doc = _safe_doc_name(connector.name, item.key)
                if doc is not None and owners[doc] != item.key:
                    logger.warning("Items %r and %r both map to document '%s'; skipping %r",
                                   owners[doc], item.key, doc, item.key)
                    counts["failed"] += 1
                    continue
                outcome = self._sync_item(job, connector, impl, item, known.get(item.key), live_docs,
                                          Path(tmp) / f"item{n}", parent)
                counts[outcome] += 1

        listed_keys = {i.key for i in listed}
        for key, prev in known.items():
            if prev.status in _LIVE and key not in listed_keys:
                try:
                    self._ingestion.remove_document(prev.doc_name)
                    self._store.upsert_item(connector.id, key, prev.doc_name, status="deleted")
                    counts["deleted"] += 1
                except Exception as e:
                    logger.warning("Removing '%s' failed: %s", prev.doc_name, e)
                    counts["failed"] += 1
        return ("partial" if counts["failed"] else "succeeded"), counts

    def _sync_item(self, job, connector, impl, item, prev: ConnectorItem, live_docs, dest_base: Path, parent) -> str:
        store, cid = self._store, connector.id
        try:
            doc = doc_name_for(connector.name, item.key)
        except ValueError as e:
            logger.warning("Skipping item %r: %s", item.key, e)
            return "skipped"
        ext = Path(doc).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            store.upsert_item(cid, item.key, doc, status="unsupported")
            return "skipped"

        drift = prev is not None and prev.status == "active" and doc not in live_docs
        known_bad = (prev is not None and prev.status == "failed" and not job.retry_failed)
        if known_bad and item.fingerprint and prev.attempted_fingerprint == item.fingerprint:
            store.upsert_item(cid, item.key, doc, status="failed")
            return "skipped"
        if (prev is not None and prev.status == "active" and not drift
                and item.fingerprint and prev.fingerprint == item.fingerprint):
            store.upsert_item(cid, item.key, doc, status="active")
            return "unchanged"

        fetched_fp = item.fingerprint or None
        try:
            dest = dest_base.with_suffix(ext)
            previous_fp = prev.fingerprint if (prev is not None and prev.status == "active" and not drift) else None
            result = impl.fetch(item, dest, previous_fingerprint=previous_fp)
            fetched_fp = result.fingerprint
            if result.not_modified:
                store.upsert_item(cid, item.key, doc, status="active", fingerprint=result.fingerprint)
                return "unchanged"
            if known_bad and prev.attempted_fingerprint == result.fingerprint:
                store.upsert_item(cid, item.key, doc, status="failed")
                return "skipped"
            sha = _sha256(dest)
            if prev is not None and prev.status == "active" and not drift and prev.sha256 == sha:
                store.upsert_item(cid, item.key, doc, status="active", fingerprint=result.fingerprint,
                                  attempted_fingerprint=result.fingerprint)
                return "unchanged"
            res = self._ingestion.ingest_connector_item(
                doc, dest, connector.kind, item.uri, job.id, parent=parent, original_filename=item.display_name,
            )
        except Exception as e:
            logger.warning("Sync of '%s' failed: %s", doc, e)
            detail = getattr(e, "detail", None) or str(e)
            store.upsert_item(cid, item.key, doc, status="failed", attempted_fingerprint=fetched_fp,
                              last_error=str(detail)[:1000])
            return "failed"

        store.upsert_item(cid, item.key, doc, status="active", fingerprint=fetched_fp,
                          attempted_fingerprint=fetched_fp, sha256=sha, last_error=None)
        if res.status == "already_exists":
            return "unchanged"
        return "updated" if (res.version or 1) > 1 and prev is not None and prev.status != "deleted" else "added"

    # ------------------------------------------------------------------ #
    def delete_connector(self, job: SyncJob) -> Tuple[str, Dict[str, int]]:
        """Remove every document of the connector, then soft-delete it."""
        counts = dict.fromkeys(COUNT_KEYS, 0)
        connector = self._store.get_any(job.connector_id)
        if connector is None:
            raise SyncError("connector not found")
        for key, item in self._store.items(connector.id).items():
            if item.status in _LIVE:
                try:
                    self._ingestion.remove_document(item.doc_name)
                    self._store.upsert_item(connector.id, key, item.doc_name, status="deleted")
                    counts["deleted"] += 1
                except Exception as e:
                    logger.warning("Removing '%s' failed: %s", item.doc_name, e)
                    counts["failed"] += 1
        if counts["failed"]:
            return "partial", counts  # keep the connector so the delete can be retried
        self._store.soft_delete(connector.id)
        return "succeeded", counts

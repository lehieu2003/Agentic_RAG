"""Keep the API's in-memory BM25 in step with index changes made by other processes.

Writers (API uploads, the sync worker) send ``NOTIFY index_changed, '<doc_name>'``
inside the transaction that commits or deletes a version. This listener
reloads that document's *active* version from Qdrant into BM25. Filtering by
the active version matters: the notification arrives right after the commit,
while the previous version's chunks may still be in Qdrant.

Notifications sent while the listener is disconnected are lost, so every
(re)connect triggers ``on_reconnect`` (a full BM25 rebuild).
"""

from __future__ import annotations

import logging
import threading
import unicodedata
from typing import Callable, Optional

import psycopg

from src.storage.document_registry import INDEX_CHANGED_CHANNEL, DocumentRegistry

logger = logging.getLogger(__name__)


class IndexChangeListener:
    def __init__(
        self,
        conninfo: str,
        registry: DocumentRegistry,
        vector_store,
        bm25,
        on_reconnect: Callable[[], None],
        poll_timeout_s: float = 0.2,
        max_backoff_s: float = 30.0,
    ) -> None:
        self._conninfo = conninfo
        self._registry = registry
        self._vector_store = vector_store
        self._bm25 = bm25
        self._on_reconnect = on_reconnect
        self._poll_timeout_s = poll_timeout_s
        self._max_backoff_s = max_backoff_s
        self._stop = threading.Event()
        self._listening = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._conn: Optional[psycopg.Connection] = None

    # ------------------------------------------------------------------ #
    def handle(self, doc_name: str) -> None:
        """Reload ``doc_name``'s active version into BM25, or drop it."""
        name = unicodedata.normalize("NFC", doc_name)
        active = self._registry.latest_active(name)
        chunks = self._vector_store.chunks_for(name, active.version) if active else []
        self._bm25.replace_document(name, chunks)
        logger.info("BM25 refreshed '%s' (%s, %d chunks)", name,
                    f"v{active.version}" if active else "removed", len(chunks))

    def is_listening(self) -> bool:
        return self._listening.is_set()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="index-change-listener", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        conn = self._conn
        if conn is not None:
            try:
                conn.cancel_safe()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout)

    # ------------------------------------------------------------------ #
    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                with psycopg.connect(self._conninfo, autocommit=True) as conn:
                    self._conn = conn
                    conn.execute(f"LISTEN {INDEX_CHANGED_CHANNEL}")
                    self._listening.set()
                    backoff = 1.0
                    self._safe_rebuild()
                    while not self._stop.is_set():
                        for note in conn.notifies(timeout=self._poll_timeout_s):
                            self._safe_handle(note.payload)
            except Exception as e:
                if self._stop.is_set():
                    break
                logger.warning("index_changed listener disconnected: %s; retrying in %.0fs", e, backoff)
            finally:
                self._listening.clear()
                self._conn = None
            self._stop.wait(backoff)
            backoff = min(backoff * 2, self._max_backoff_s)

    def _safe_handle(self, doc_name: str) -> None:
        try:
            self.handle(doc_name)
        except Exception as e:
            logger.warning("BM25 refresh of '%s' failed: %s", doc_name, e)

    def _safe_rebuild(self) -> None:
        try:
            self._on_reconnect()
        except Exception as e:
            logger.warning("BM25 rebuild after listener connect failed: %s", e)

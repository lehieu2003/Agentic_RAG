"""Lineage event emitters for ingestion runs.

:class:`NullEmitter` is used when OpenLineage is disabled. Emitters must never
raise: lineage reporting is best-effort and cannot break ingestion.
"""

from typing import Protocol
from uuid import UUID

from src.models import DocumentVersion


class LineageEmitter(Protocol):
    def run_started(self, run_id: UUID, doc_name: str, source_uri: str) -> None: ...

    def run_completed(self, run_id: UUID, doc_name: str, source_uri: str, version: DocumentVersion) -> None: ...

    def run_failed(self, run_id: UUID, doc_name: str, source_uri: str, error: str) -> None: ...


class NullEmitter:
    """No-op emitter (OpenLineage disabled)."""

    def run_started(self, run_id: UUID, doc_name: str, source_uri: str) -> None:
        return None

    def run_completed(self, run_id: UUID, doc_name: str, source_uri: str, version: DocumentVersion) -> None:
        return None

    def run_failed(self, run_id: UUID, doc_name: str, source_uri: str, error: str) -> None:
        return None

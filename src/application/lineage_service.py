"""Lineage use-cases: trace an answer to its sources, find answers using a version."""

import unicodedata

from src.domain.exceptions import NotFoundError
from src.models import MessageLineage, VersionUsagesResponse
from src.storage.lineage_store import LineageStore


class LineageService:
    """Read-only lineage queries over the shared store."""

    def __init__(self, store: LineageStore) -> None:
        self._store = store

    def message_lineage(self, message_id: str) -> MessageLineage:
        lineage = self._store.message_lineage(message_id)
        if lineage is None:
            raise NotFoundError("Answer message not found")
        return lineage

    def version_usages(self, doc_name: str, version: int, limit: int, offset: int) -> VersionUsagesResponse:
        name = unicodedata.normalize("NFC", doc_name)
        usages = self._store.version_usages(name, version, limit, offset)
        if usages is None:
            raise NotFoundError("Document version not found")
        return usages

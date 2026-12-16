"""Lineage event emitters for ingestion runs.

:class:`NullEmitter` is used when OpenLineage is disabled. Emitters must never
raise: lineage reporting is best-effort and cannot break ingestion.
"""

import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Protocol
from urllib.parse import urlparse
from uuid import UUID

import attr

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


# --------------------------------------------------------------------------- #
# OpenLineage
# --------------------------------------------------------------------------- #
logger = logging.getLogger(__name__)

JOB_NAME = "ingest_document"
PRODUCER = "https://github.com/lehieu2003/Agentic_RAG"


def _facet_classes():
    from openlineage.client.generated.base import DatasetFacet

    @attr.define
    class RagIngestionQualityDatasetFacet(DatasetFacet):
        """Custom facet: per-version ingestion quality of the indexed document."""

        docName: str  # noqa: N815
        docVersion: int  # noqa: N815
        sha256: str
        quality: Dict[str, Any]

        @staticmethod
        def _get_schema() -> str:
            return "https://github.com/lehieu2003/Agentic_RAG/schemas/RagIngestionQualityDatasetFacet.json"

    return RagIngestionQualityDatasetFacet


class OpenLineageEmitter:
    """Sends START / COMPLETE / FAIL run events for document ingestion.

    Job ``ingest_document`` reads the archived source file (input dataset)
    and writes the Qdrant collection (output dataset, with row count and a
    custom ``ragIngestionQuality`` facet). Events are sent from a single
    background thread; every failure is logged and swallowed.
    """

    def __init__(
        self,
        url: str,
        namespace: str,
        qdrant_namespace: str,
        collection: str,
        transport: Optional[Any] = None,
    ) -> None:
        from openlineage.client import OpenLineageClient

        if transport is None:
            from openlineage.client.transport.http import HttpConfig, HttpTransport

            # No retries and a short timeout: lineage must never slow ingestion down.
            transport = HttpTransport(HttpConfig(url=url, timeout=5.0, retry={"total": 0}))
        self._client = OpenLineageClient(transport=transport)
        self._namespace = namespace
        self._qdrant_namespace = qdrant_namespace
        self._collection = collection
        self._file_namespace = f"file://{socket.gethostname()}"
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openlineage")

    # -- public API -------------------------------------------------------- #
    def run_started(self, run_id: UUID, doc_name: str, source_uri: str) -> None:
        self._submit("START", run_id, source_uri)

    def run_completed(self, run_id: UUID, doc_name: str, source_uri: str, version: DocumentVersion) -> None:
        self._submit("COMPLETE", run_id, source_uri, version=version)

    def run_failed(self, run_id: UUID, doc_name: str, source_uri: str, error: str) -> None:
        self._submit("FAIL", run_id, source_uri, error=error)

    def flush(self) -> None:
        """Wait for queued events (tests, shutdown)."""
        self._executor.submit(lambda: None).result()

    def close(self) -> None:
        self._executor.shutdown(wait=True)

    # -- internals --------------------------------------------------------- #
    def _submit(self, state: str, run_id: UUID, source_uri: str, **kwargs: Any) -> None:
        try:
            self._executor.submit(self._emit, state, run_id, source_uri, **kwargs)
        except Exception as e:  # executor shut down
            logger.warning("OpenLineage event not queued: %s", e)

    def _emit(self, state: str, run_id: UUID, source_uri: str,
              version: Optional[DocumentVersion] = None, error: Optional[str] = None) -> None:
        try:
            self._client.emit(self._build_event(state, run_id, source_uri, version, error))
        except Exception as e:
            logger.warning("OpenLineage emit (%s) failed: %s", state, e)

    def _build_event(self, state, run_id, source_uri, version, error):
        from openlineage.client.event_v2 import InputDataset, Job, OutputDataset, Run, RunEvent, RunState
        from openlineage.client.facet_v2 import error_message_run, output_statistics_output_dataset

        run_facets = {}
        if error is not None:
            run_facets["errorMessage"] = error_message_run.ErrorMessageRunFacet(
                message=error, programmingLanguage="python"
            )

        output_facets, dataset_facets = {}, {}
        if version is not None:
            output_facets["outputStatistics"] = output_statistics_output_dataset.OutputStatisticsOutputDatasetFacet(
                rowCount=version.chunks
            )
            dataset_facets["ragIngestionQuality"] = _facet_classes()(
                docName=version.doc_name, docVersion=version.version, sha256=version.sha256,
                quality=version.quality.model_dump(mode="json"),
            )

        return RunEvent(
            eventType=getattr(RunState, state),
            eventTime=datetime.now(timezone.utc).isoformat(),
            run=Run(runId=str(run_id), facets=run_facets),
            job=Job(namespace=self._namespace, name=JOB_NAME),
            producer=PRODUCER,
            inputs=[InputDataset(namespace=self._file_namespace, name=source_uri)],
            outputs=[OutputDataset(
                namespace=self._qdrant_namespace, name=self._collection,
                facets=dataset_facets, outputFacets=output_facets,
            )],
        )


def build_emitter(settings) -> "LineageEmitter":
    """OpenLineage emitter from settings, or a no-op when ``openlineage_url`` is empty."""
    if not settings.openlineage_url:
        return NullEmitter()
    host = urlparse(settings.qdrant_url).netloc if settings.qdrant_url else "embedded"
    return OpenLineageEmitter(
        url=settings.openlineage_url,
        namespace=settings.openlineage_namespace,
        qdrant_namespace=f"qdrant://{host}",
        collection=settings.qdrant_collection,
    )

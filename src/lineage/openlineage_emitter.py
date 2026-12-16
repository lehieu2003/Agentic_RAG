"""Lineage event emitters for ingestion runs.

:class:`NullEmitter` is used when OpenLineage is disabled. Emitters must never
raise: lineage reporting is best-effort and cannot break ingestion.
"""

import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Protocol, Tuple
from urllib.parse import urlparse
from uuid import UUID

import attr

from src.models import DocumentVersion


# (parent run id, parent job name): the sync job that caused a document run.
Parent = Optional[Tuple[UUID, str]]


class LineageEmitter(Protocol):
    def run_started(self, run_id: UUID, doc_name: str, source_uri: str, parent: Parent = None) -> None: ...

    def run_completed(self, run_id: UUID, doc_name: str, source_uri: str, version: DocumentVersion,
                      parent: Parent = None) -> None: ...

    def run_failed(self, run_id: UUID, doc_name: str, source_uri: str, error: str, parent: Parent = None) -> None: ...

    def sync_started(self, job_id: UUID, connector_name: str, source_uri: str) -> None: ...

    def sync_completed(self, job_id: UUID, connector_name: str, source_uri: str, counts: Dict[str, int]) -> None: ...

    def sync_failed(self, job_id: UUID, connector_name: str, source_uri: str, error: str) -> None: ...


class NullEmitter:
    """No-op emitter (OpenLineage disabled)."""

    def run_started(self, run_id, doc_name, source_uri, parent=None) -> None:
        return None

    def run_completed(self, run_id, doc_name, source_uri, version, parent=None) -> None:
        return None

    def run_failed(self, run_id, doc_name, source_uri, error, parent=None) -> None:
        return None

    def sync_started(self, job_id, connector_name, source_uri) -> None:
        return None

    def sync_completed(self, job_id, connector_name, source_uri, counts) -> None:
        return None

    def sync_failed(self, job_id, connector_name, source_uri, error) -> None:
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
    def run_started(self, run_id: UUID, doc_name: str, source_uri: str, parent: Parent = None) -> None:
        self._submit("START", run_id, source_uri, parent=parent)

    def run_completed(self, run_id: UUID, doc_name: str, source_uri: str, version: DocumentVersion,
                      parent: Parent = None) -> None:
        self._submit("COMPLETE", run_id, source_uri, version=version, parent=parent)

    def run_failed(self, run_id: UUID, doc_name: str, source_uri: str, error: str, parent: Parent = None) -> None:
        self._submit("FAIL", run_id, source_uri, error=error, parent=parent)

    def sync_started(self, job_id: UUID, connector_name: str, source_uri: str) -> None:
        self._submit("START", job_id, source_uri, job_name=f"sync_{connector_name}")

    def sync_completed(self, job_id: UUID, connector_name: str, source_uri: str, counts: Dict[str, int]) -> None:
        self._submit("COMPLETE", job_id, source_uri, job_name=f"sync_{connector_name}", counts=counts)

    def sync_failed(self, job_id: UUID, connector_name: str, source_uri: str, error: str) -> None:
        self._submit("FAIL", job_id, source_uri, job_name=f"sync_{connector_name}", error=error)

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
              version: Optional[DocumentVersion] = None, error: Optional[str] = None,
              parent: Parent = None, job_name: str = None, counts: Optional[Dict[str, int]] = None) -> None:
        try:
            self._client.emit(self._build_event(state, run_id, source_uri, version, error,
                                                parent=parent, job_name=job_name, counts=counts))
        except Exception as e:
            logger.warning("OpenLineage emit (%s) failed: %s", state, e)

    def _build_event(self, state, run_id, source_uri, version, error, parent=None, job_name=None, counts=None):
        from openlineage.client.event_v2 import InputDataset, Job, OutputDataset, Run, RunEvent, RunState
        from openlineage.client.facet_v2 import error_message_run, output_statistics_output_dataset, parent_run

        run_facets = {}
        if error is not None:
            run_facets["errorMessage"] = error_message_run.ErrorMessageRunFacet(
                message=error, programmingLanguage="python"
            )
        if parent is not None:
            parent_id, parent_job = parent
            run_facets["parent"] = parent_run.ParentRunFacet(
                run=parent_run.Run(runId=str(parent_id)),
                job=parent_run.Job(namespace=self._namespace, name=parent_job),
            )
        if counts is not None:
            output_facets_sync = output_statistics_output_dataset.OutputStatisticsOutputDatasetFacet(
                rowCount=int(counts.get("added", 0)) + int(counts.get("updated", 0))
            )

        output_facets, dataset_facets = {}, {}
        if counts is not None:
            output_facets["outputStatistics"] = output_facets_sync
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
            job=Job(namespace=self._namespace, name=job_name or JOB_NAME),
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

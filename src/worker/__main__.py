"""Entry point: ``python -m src.worker``.

Needs a Qdrant *server* (``QDRANT_URL``): the embedded mode holds an exclusive
file lock and cannot be shared with the API process.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
from pathlib import Path

from src.config import settings

logger = logging.getLogger("src.worker")


def main() -> None:
    if not settings.qdrant_url:
        raise SystemExit("The sync worker needs a Qdrant server: set QDRANT_URL (embedded Qdrant cannot be shared).")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from src.application.bootstrap import build_embedding_model, build_vector_store
    from src.application.ingestion_service import IngestionService
    from src.application.sync_runner import SyncRunner
    from src.ingestion.ocr_engine import OcrEngine
    from src.lineage.openlineage_emitter import build_emitter
    from src.retrieval.local import LocalRetriever
    from src.storage.connector_store import ConnectorStore
    from src.storage.db import create_pool
    from src.storage.document_registry import DocumentRegistry
    from src.storage.file_archive import FileArchive
    from src.storage.lineage_store import LineageStore
    from src.worker.loop import Worker

    pool = create_pool(settings.database_url)
    emitter = build_emitter(settings)
    embedding = build_embedding_model(settings)
    vector_store = build_vector_store(settings, embedding.dimension)
    store = ConnectorStore(pool)
    ingestion = IngestionService(
        retriever=LocalRetriever(embedding_model=embedding, vector_store=vector_store),
        ocr_engine=OcrEngine(),
        embedding_model=embedding,
        registry=DocumentRegistry(pool),
        lineage=LineageStore(pool),
        archive=FileArchive(Path(settings.upload_dir)),
        emitter=emitter,
        connectors=store,
    )
    try:
        logger.info("Startup reconcile: %s", ingestion.reconcile())
    except Exception as e:
        logger.warning("Startup reconcile failed: %s", e)

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    worker_id = f"{socket.gethostname()}-{os.getpid()}"
    logger.info("Sync worker %s started", worker_id)
    try:
        Worker(store, SyncRunner(store, ingestion, emitter), worker_id).run_forever(stop)
    finally:
        logger.info("Sync worker %s stopping", worker_id)
        if hasattr(emitter, "close"):
            emitter.close()
        vector_store.close()
        pool.close()


if __name__ == "__main__":
    main()

"""Move the SQLite data (chat history, document registry) into PostgreSQL.

Optionally re-ingest every file in the upload directory so documents indexed
before versioning existed get a full lineage record (v1, source, run, chunks,
quality). Safe to run repeatedly: rows are copied with ON CONFLICT DO NOTHING
and documents that already have an active version are skipped.

Usage:
    python scripts/migrate_sqlite_to_postgres.py --dry-run
    python scripts/migrate_sqlite_to_postgres.py
    python scripts/migrate_sqlite_to_postgres.py --reingest        # asks before writing to Qdrant
    python scripts/migrate_sqlite_to_postgres.py --reingest --yes
"""

import argparse
import json
import sqlite3
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Tuple

_repo_root = str(Path(__file__).resolve().parent.parent)
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)

from psycopg.types.json import Jsonb  # noqa: E402

from src.config import settings  # noqa: E402
from src.storage.db import create_pool, run_migrations  # noqa: E402

Counts = Dict[str, Tuple[int, int]]  # table -> (rows in SQLite, rows inserted)
SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".txt", ".png", ".jpg", ".jpeg"}


def _ts(value) -> datetime:
    """SQLite text timestamp ('...Z' or isoformat) -> aware UTC datetime."""
    if not value:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _json(value):
    return Jsonb(json.loads(value)) if value else None


def _read(sqlite_path: Path, sql: str):
    conn = sqlite3.connect(sqlite_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def migrate_sessions(sqlite_path: Path, pool) -> Counts:
    """Copy sessions and messages; returns {} when the SQLite file does not exist."""
    if not Path(sqlite_path).is_file():
        return {}
    sessions = _read(sqlite_path, "SELECT * FROM sessions ORDER BY created_at, rowid")
    messages = _read(sqlite_path, "SELECT * FROM messages ORDER BY created_at, rowid")
    s_new = m_new = 0
    with pool.connection() as conn:
        for r in sessions:
            s_new += conn.execute(
                "INSERT INTO sessions (id, title, created_at, updated_at) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (r["id"], r["title"], _ts(r["created_at"]), _ts(r["updated_at"])),
            ).rowcount
        for r in messages:
            m_new += conn.execute(
                "INSERT INTO messages (id, session_id, role, content, standalone_question, citations, "
                "reasoning_steps, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (r["id"], r["session_id"], r["role"], r["content"], r["standalone_question"],
                 _json(r["citations_json"]), _json(r["reasoning_steps_json"]), _ts(r["created_at"])),
            ).rowcount
    return {"sessions": (len(sessions), s_new), "messages": (len(messages), m_new)}


def migrate_registry(sqlite_path: Path, pool) -> Counts:
    """Copy document_versions; returns {} when the SQLite file does not exist."""
    if not Path(sqlite_path).is_file():
        return {}
    rows = _read(sqlite_path, "SELECT * FROM document_versions ORDER BY id")
    new = 0
    with pool.connection() as conn:
        for r in rows:
            new += conn.execute(
                "INSERT INTO document_versions (doc_name, version, sha256, size_bytes, status, pages, "
                "chunks, quality, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (doc_name, version) DO NOTHING",
                (unicodedata.normalize("NFC", r["doc_name"]), r["version"], r["sha256"], r["size_bytes"],
                 r["status"], r["pages"], r["chunks"], _json(r["quality_json"]), _ts(r["created_at"])),
            ).rowcount
    return {"document_versions": (len(rows), new)}


def _upload_files(upload_dir: Path):
    return sorted(
        (p for p in Path(upload_dir).iterdir()
         if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in SUPPORTED_EXTENSIONS),
        key=lambda p: p.name.lower(),
    )


def reingest_uploads(service, upload_dir: Path) -> Dict[str, int]:
    """Re-ingest every upload without an active version; one failure never stops the rest."""
    registry = service._registry()
    counts = {"reingested": 0, "skipped": 0, "failed": 0}
    for path in _upload_files(upload_dir):
        name = unicodedata.normalize("NFC", path.name)
        if registry.latest_active(name) is not None:
            counts["skipped"] += 1
            continue
        try:
            result = service.ingest_existing_file(path)
            print(f"  ✓ {name}: v{result.version}, {result.chunks_indexed} chunks")
            counts["reingested"] += 1
        except Exception as e:
            detail = getattr(e, "detail", None) or str(e)
            print(f"  ✗ {name}: {detail}")
            counts["failed"] += 1
    return counts


def _build_service(pool):
    """Wire the ingestion pipeline against the configured Qdrant (as the API does)."""
    from src.application.ingestion_service import IngestionService
    from src.ingestion.ocr_engine import OcrEngine
    from src.lineage.openlineage_emitter import build_emitter
    from src.retrieval.local import LocalRetriever
    from src.storage.document_registry import DocumentRegistry
    from src.storage.file_archive import FileArchive
    from src.storage.lineage_store import LineageStore
    from src.vector_store.embedding import EmbeddingModel
    from src.vector_store.qdrant_store import QdrantVectorStore

    embedder = EmbeddingModel(
        settings.embedding_model, device=settings.embedding_device or None,
        max_seq_length=settings.embedding_max_seq_length, batch_size=settings.embedding_batch_size,
    )
    store = QdrantVectorStore(
        storage_path=settings.qdrant_path, collection_name=settings.qdrant_collection,
        vector_size=embedder.dimension, url=settings.qdrant_url or None,
        api_key=settings.qdrant_api_key or None,
    )
    if settings.qdrant_url and store.url is None:
        raise SystemExit("Qdrant Cloud unreachable (fell back to local storage); refusing to re-ingest.")
    service = IngestionService(
        retriever=LocalRetriever(embedder, store), ocr_engine=OcrEngine(), embedding_model=embedder,
        registry=DocumentRegistry(pool), lineage=LineageStore(pool),
        archive=FileArchive(Path(settings.upload_dir)), emitter=build_emitter(settings),
    )
    return service, store


def _print_counts(counts: Counts) -> None:
    for table, (source, inserted) in counts.items():
        print(f"  {table:<18} SQLite {source:>5}  →  inserted {inserted:>5}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sessions", default="data/chat_history.db")
    parser.add_argument("--registry", default="data/document_registry.db")
    parser.add_argument("--reingest", action="store_true", help="Re-ingest uploads without an active version.")
    parser.add_argument("--yes", action="store_true", help="Do not ask before writing to Qdrant.")
    parser.add_argument("--dry-run", action="store_true", help="Only report what would be copied.")
    args = parser.parse_args()

    print(f"PostgreSQL : {settings.database_url.rsplit('@', 1)[-1]}")
    if args.dry_run:
        for label, path, table in (("sessions", args.sessions, "sessions"),
                                   ("messages", args.sessions, "messages"),
                                   ("registry", args.registry, "document_versions")):
            n = len(_read(Path(path), f"SELECT 1 FROM {table}")) if Path(path).is_file() else 0
            print(f"  {label:<10} {n:>5} row(s) in {path}")
        print(f"  uploads    {len(_upload_files(Path(settings.upload_dir))):>5} file(s) in {settings.upload_dir}")
        return

    run_migrations(settings.database_url)
    pool = create_pool(settings.database_url)
    try:
        _print_counts(migrate_sessions(Path(args.sessions), pool))
        _print_counts(migrate_registry(Path(args.registry), pool))

        if args.reingest:
            where = settings.qdrant_url or f"local:{settings.qdrant_path}"
            print(f"Re-ingest into Qdrant {where} / collection '{settings.qdrant_collection}'")
            if not args.yes and input("Write to this collection? [y/N] ").strip().lower() != "y":
                print("Re-ingest cancelled.")
                return
            service, store = _build_service(pool)
            try:
                print(reingest_uploads(service, Path(settings.upload_dir)))
            finally:
                store.close()
    finally:
        pool.close()


if __name__ == "__main__":
    main()

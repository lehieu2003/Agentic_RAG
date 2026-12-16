"""Document ingestion use-cases: upload, list, locate, and delete.

Pipeline orchestration extracted from the API router so the web layer only
parses requests. All business-rule failures raise
``src.domain.exceptions``; HTTP mapping happens at the API edge.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import logging
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Dict, List, Optional, Tuple
import unicodedata
import uuid

from src.config import settings
from src.domain.exceptions import (
    DocumentExtractionError,
    DocumentOwnedByConnectorError,
    DomainError,
    IndexingNotSupportedError,
    NotFoundError,
    RetrievalError,
    UploadTooLargeError,
    UnsupportedFileTypeError,
)
from src.ingestion.chunker import chunk_document
from src.ingestion.document_extractor import extract_pages_from_document
from src.ingestion.quality import compute_quality
from src.ingestion.tokenization import get_chunk_token_limit
from src.models import (
    DocumentVersion,
    FileSummary,
    IngestionJobResponse,
    IngestionJobStatus,
    RegistrySummary,
    UploadResponse,
)
from src.retrieval.base import BaseRetriever
from src.lineage.openlineage_emitter import LineageEmitter, NullEmitter
from src.storage.document_registry import DocumentRegistry
from src.storage.file_archive import FileArchive
from src.storage.lineage_store import LineageStore

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from src.storage.connector_store import ConnectorStore

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".txt", ".html", ".png", ".jpg", ".jpeg"}


@dataclass
class StoredUpload:
    """Outcome of :meth:`IngestionService._store_upload`.

    ``path`` is the immutable archive copy (``.versions/<sha256><ext>``); the
    served file is only replaced once the new version has been committed.
    """

    filename: str
    path: Path
    sha256: str
    duplicate: bool = False
    duplicate_of: Optional[str] = None
    original_filename: Optional[str] = None
    # Lineage of where the bytes came from (UI upload unless a connector says otherwise).
    source_type: str = "upload"
    source_uri: Optional[str] = None
    sync_job_id: Optional[uuid.UUID] = None
    # (parent run id, parent job name) for the OpenLineage parent facet.
    parent: Optional[Tuple[uuid.UUID, str]] = None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


class IngestionService:
    """Owns the document lifecycle: storage, extraction, chunking, indexing."""

    def __init__(
        self,
        retriever: Optional[BaseRetriever] = None,
        ocr_engine: Any = None,
        embedding_model: Any = None,
        registry: Optional[DocumentRegistry] = None,
        lineage: Optional[LineageStore] = None,
        archive: Optional[FileArchive] = None,
        emitter: Optional[LineageEmitter] = None,
        connectors: Optional["ConnectorStore"] = None,
    ) -> None:
        """Wire the collaborators resolved from ``app.state``.

        ``retriever``/``ocr_engine``/``embedding_model`` may be ``None`` when
        the application is starting up; read-style use-cases still work and
        ingestion reports a clear error instead.
        """
        self._retriever = retriever
        self._ocr_engine = ocr_engine
        self._embedding_model = embedding_model
        self._registry_obj = registry
        self._lineage = lineage
        self._archive = archive
        self._emitter: LineageEmitter = emitter or NullEmitter()
        self._connectors = connectors

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #

    def _registry(self) -> DocumentRegistry:
        """Version registry backed by the shared PostgreSQL pool."""
        if self._registry_obj is None:
            raise RetrievalError("Document registry not initialized.")
        return self._registry_obj

    @staticmethod
    def _get_upload_dir() -> Path:
        """Ensure and return the upload directory path from settings."""
        upload_path = Path(settings.upload_dir)
        upload_path.mkdir(parents=True, exist_ok=True)
        return upload_path

    def _resolve_file(self, safe_filename: str) -> Optional[Path]:
        """Locate an uploaded file, tolerating Unicode naming differences.

        Falls back to a directory scan comparing NFC-normalized names, so a
        file stored under a differently-normalized byte sequence still matches.
        """
        upload_dir = self._get_upload_dir()
        file_path = upload_dir / safe_filename
        if file_path.is_file():
            return file_path
        for cand in upload_dir.iterdir():
            if cand.is_file() and unicodedata.normalize("NFC", cand.name) == safe_filename:
                return cand
        return None

    def _ensure_not_connector_owned(self, doc_name: str) -> None:
        owner = self._connectors.owner_of(doc_name) if self._connectors is not None else None
        if owner is not None:
            raise DocumentOwnedByConnectorError(
                f"'{doc_name}' is managed by connector '{owner}'; change or remove it at the source."
            )

    # ------------------------------------------------------------------ #
    # Use-cases
    # ------------------------------------------------------------------ #
    def ingest(self, filename: Optional[str], fileobj: BinaryIO) -> UploadResponse:
        """Store, extract, chunk, and index an uploaded document (synchronous).

        Raises :class:`UnsupportedFileTypeError`, :class:`DocumentExtractionError`,
        :class:`IndexingNotSupportedError`, or :class:`RetrievalError` on failure;
        the live version of the document is left untouched when anything fails.
        """
        stored = self._store_upload(filename, fileobj)
        if stored.duplicate:
            return self._already_exists_response(stored)
        return self._process_stored_file(stored)

    def ingest_existing_file(self, path: Path) -> UploadResponse:
        """Ingest a file already in the upload directory as a new version.

        For re-ingesting a corpus indexed before versioning existed: skips the
        upload deduplication (the legacy chunks would count as a duplicate),
        archives the bytes and runs the normal failure-safe version switch,
        which removes the legacy unversioned chunks only after the commit.
        """
        doc_name = unicodedata.normalize("NFC", path.name)
        ext = path.suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise UnsupportedFileTypeError(f"Unsupported file format: {ext}")
        if self._retriever is None:
            raise RetrievalError("Retriever service not initialized.")
        digest = _sha256_file(path)
        archive_path = self._file_archive().store(path, digest, ext)
        return self._process_stored_file(
            StoredUpload(doc_name, archive_path, digest, original_filename=path.name)
        )

    def ingest_connector_item(
        self,
        doc_name: str,
        path: Path,
        source_type: str,
        uri: str,
        sync_job_id: Optional[uuid.UUID],
        parent: Optional[Tuple[uuid.UUID, str]] = None,
        original_filename: Optional[str] = None,
    ) -> UploadResponse:
        """Ingest one item fetched by a connector as a new version of ``doc_name``.

        Same failure-safe path as uploads (archive -> index next to live ->
        commit -> switch), without the upload-only checks: no size limit and
        no cross-name content dedup. Unchanged content returns ``already_exists``.
        """
        doc_name = unicodedata.normalize("NFC", doc_name)
        ext = Path(doc_name).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise UnsupportedFileTypeError(f"Unsupported file format: {ext}")
        if self._retriever is None:
            raise RetrievalError("Retriever service not initialized.")
        digest = _sha256_file(path)
        archive_path = self._file_archive().store(path, digest, ext)
        return self._process_stored_file(
            StoredUpload(
                doc_name, archive_path, digest, original_filename=original_filename or path.name,
                source_type=source_type, source_uri=uri, sync_job_id=sync_job_id, parent=parent,
            )
        )

    def start_ingestion_job(
        self,
        filename: Optional[str],
        fileobj: BinaryIO,
        job_store,
    ) -> IngestionJobResponse:
        """Store the upload and register a background job for heavy processing.

        The synchronous part is deliberately tiny (validation + archive write)
        so the HTTP response returns fast; extraction, OCR, chunking, and
        indexing happen in :meth:`run_ingestion_job`.
        """
        stored = self._store_upload(filename, fileobj)
        job = job_store.create(stored.filename, job_id=uuid.uuid4().hex)
        if stored.duplicate:
            job_store.mark_finished(
                job.job_id,
                IngestionJobStatus.ALREADY_EXISTS,
                result=self._already_exists_response(stored),
            )
            return job_store.get(job.job_id)
        job_store.attach_payload(job.job_id, stored)
        return job

    def run_ingestion_job(self, job_id: str, job_store) -> None:
        """Process a stored upload in the background and update the job record."""
        job = job_store.get(job_id)
        if job is None:
            return
        job_store.mark_running(job_id)

        stored = job_store.payload(job_id)
        if stored is None or not stored.path.is_file():
            job_store.mark_finished(
                job_id,
                IngestionJobStatus.FAILED,
                error=f"Stored file '{job.filename}' disappeared before processing.",
            )
            return

        try:
            result = self._process_stored_file(stored)
            status = (
                IngestionJobStatus.ALREADY_EXISTS
                if result.status == "already_exists"
                else IngestionJobStatus.SUCCESS
            )
            job_store.mark_finished(job_id, status, result=result)
        except Exception as e:
            logger.warning("Background ingestion of '%s' failed: %s", job.filename, e)
            detail = e.detail if isinstance(e, DomainError) else str(e)
            job_store.mark_finished(job_id, IngestionJobStatus.FAILED, error=detail)

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _already_exists_response(stored: "StoredUpload") -> UploadResponse:
        if stored.duplicate_of and stored.duplicate_of != stored.filename:
            message = (
                f"Nội dung của '{stored.filename}' trùng khớp (SHA-256) với tài liệu đã lập chỉ mục "
                f"'{stored.duplicate_of}'. Bỏ qua nạp trùng lặp."
            )
        else:
            message = f"Tài liệu '{stored.filename}' đã tồn tại trên hệ thống. Bỏ qua nạp trùng lặp."
        return UploadResponse(
            filename=stored.filename,
            pages_extracted=0,
            pages_digital=0,
            pages_scanned_ocr=0,
            chunks_indexed=0,
            status="already_exists",
            message=message,
            sha256=stored.sha256,
            duplicate_of=stored.duplicate_of or stored.filename,
        )

    def _lineage_store(self) -> LineageStore:
        if self._lineage is None:
            raise RetrievalError("Lineage store not initialized.")
        return self._lineage

    def _file_archive(self) -> FileArchive:
        return self._archive or FileArchive(self._get_upload_dir())

    def _record_skipped(self, doc_name: str) -> None:
        lineage = self._lineage_store()
        lineage.finish_run(lineage.start_run(doc_name, None), "skipped")

    def _store_upload(self, filename: Optional[str], fileobj: BinaryIO) -> "StoredUpload":
        """Validate, hash, deduplicate by content, and archive the raw upload.

        Nothing live changes here: the bytes go to the content-addressed
        archive, and the version switch-over happens in
        :meth:`_process_stored_file`.

        * same name live with the same SHA-256          -> duplicate
        * not live, hash active under another name      -> duplicate of that document
        * otherwise                                     -> new version (1 or N+1)

        Raises :class:`UnsupportedFileTypeError` / :class:`RetrievalError` /
        :class:`UploadTooLargeError`.
        """
        raw_filename = Path(filename).name if filename else "uploaded_document"
        safe_filename = unicodedata.normalize("NFC", raw_filename)
        self._ensure_not_connector_owned(safe_filename)
        ext = Path(safe_filename).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise UnsupportedFileTypeError(
                f"Unsupported file format: {ext}. Supported formats: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
            )

        if self._retriever is None:
            raise RetrievalError("Retriever service not initialized.")

        upload_dir = self._get_upload_dir()
        target_path = upload_dir / safe_filename

        # Stream to a temp file while hashing; bounded by MAX_UPLOAD_MB so a huge
        # body cannot fill the disk.
        max_bytes = int(settings.max_upload_mb * 1024 * 1024)
        tmp_target = upload_dir / f".{uuid.uuid4().hex[:12]}{ext}.tmp"
        hasher = hashlib.sha256()
        try:
            written = 0
            with open(tmp_target, "wb") as f:
                while True:
                    buffer = fileobj.read(1024 * 1024)
                    if not buffer:
                        break
                    written += len(buffer)
                    if max_bytes and written > max_bytes:
                        raise UploadTooLargeError(
                            f"File '{filename}' exceeds the upload limit of {settings.max_upload_mb:g} MB."
                        )
                    hasher.update(buffer)
                    f.write(buffer)
            digest = hasher.hexdigest()

            registry = self._registry()
            active_docs = self._retriever.get_indexed_doc_names()
            active_docs_norm = {unicodedata.normalize("NFC", d) for d in active_docs}
            indexed = safe_filename in active_docs_norm and target_path.exists()

            if indexed:
                current = registry.latest_active(safe_filename)
                # Documents ingested before the registry existed have no row: hash the file.
                current_hash = current.sha256 if current else _sha256_file(target_path)
                if current_hash == digest:
                    self._record_skipped(safe_filename)
                    return StoredUpload(safe_filename, target_path, digest, duplicate=True,
                                        duplicate_of=safe_filename)
            else:
                other = registry.find_active_by_hash(digest)
                if other is not None and self._connectors is not None and self._connectors.owner_of(other.doc_name):
                    # Never record a user's upload as a copy of a connector document:
                    # the connector may delete it when the source does.
                    other = None
                if other is not None and other.doc_name in active_docs_norm:
                    self._record_skipped(safe_filename)
                    return StoredUpload(safe_filename, target_path, digest, duplicate=True,
                                        duplicate_of=other.doc_name)

            archive_path = self._file_archive().store(tmp_target, digest, ext)
        finally:
            tmp_target.unlink(missing_ok=True)

        return StoredUpload(safe_filename, archive_path, digest, original_filename=raw_filename)

    def _process_stored_file(self, stored: "StoredUpload") -> UploadResponse:
        """Extract, chunk, index and commit a new version, then switch it live.

        Order: index the new version's chunks next to the live ones -> commit
        version + chunks + run in Postgres -> drop the previous version's
        chunks -> replace the served file. Any failure before the commit
        removes the new chunks and leaves the live version untouched.
        """
        doc_name = stored.filename
        lineage = self._lineage_store()
        registry = self._registry()

        with registry.document_lock(doc_name):
            previous = registry.latest_active(doc_name)
            live = {unicodedata.normalize("NFC", d) for d in self._retriever.get_indexed_doc_names()}
            if previous is not None and previous.sha256 == stored.sha256 and doc_name in live:
                # A concurrent upload of the same content won the race.
                self._record_skipped(doc_name)
                return self._already_exists_response(
                    StoredUpload(doc_name, stored.path, stored.sha256, duplicate=True, duplicate_of=doc_name)
                )

            source_uri = stored.source_uri or str(stored.path)
            source_id = lineage.upsert_source(stored.source_type, source_uri, stored.original_filename)
            run_id = lineage.start_run(doc_name, source_id, stored.sync_job_id)
            self._emitter.run_started(run_id, doc_name, source_uri, parent=stored.parent)

            version = None
            try:
                version = registry.next_version(doc_name)
                pages, chunks = self._extract_and_chunk(stored.path, doc_name, stored.original_filename)
                for chunk in chunks:
                    chunk.metadata["content_hash"] = stored.sha256
                    chunk.metadata["doc_version"] = version
                try:
                    self._retriever.index_chunks(chunks)
                except NotImplementedError as e:
                    raise IndexingNotSupportedError(
                        "Document indexing is not supported by the active retrieval backend (e.g. gRPC mode)."
                    ) from e

                quality = compute_quality(pages, chunks)
                committed = registry.commit_version(
                    doc_name=doc_name,
                    version=version,
                    sha256=stored.sha256,
                    size_bytes=stored.path.stat().st_size,
                    pages=len(pages),
                    quality=quality,
                    chunks=chunks,
                    source_id=source_id,
                    run_id=run_id,
                )
            except Exception as e:
                detail = e.detail if isinstance(e, DomainError) else str(e)
                if version is not None:
                    # Indexing may have written part of the batch (dense before
                    # sparse, Qdrant in batches) before failing: always clean up.
                    self._safe_delete_version(doc_name, version)
                try:
                    lineage.finish_run(run_id, "failed", error=detail)
                except Exception as log_err:
                    logger.warning("Could not record failed run %s: %s", run_id, log_err)
                self._emitter.run_failed(run_id, doc_name, source_uri, detail, parent=stored.parent)
                raise

            self._emitter.run_completed(run_id, doc_name, source_uri, committed, parent=stored.parent)
            self._switch_live(doc_name, stored.path, previous)

        if quality.warnings:
            logger.warning("Ingestion quality warnings for '%s': %s", doc_name, quality.warnings)

        scanned_count = sum(1 for p in pages if p.get("is_scanned"))
        return UploadResponse(
            filename=doc_name,
            pages_extracted=len(pages),
            pages_digital=len(pages) - scanned_count,
            pages_scanned_ocr=scanned_count,
            chunks_indexed=len(chunks),
            status="updated" if version > 1 else "success",
            message=f"Indexed version {version}." if version > 1 else None,
            sha256=stored.sha256,
            version=version,
            quality=quality,
        )

    def _safe_delete_version(self, doc_name: str, version: Optional[int]) -> None:
        try:
            self._retriever.delete_by_doc_version(doc_name, version)
        except Exception as e:
            logger.warning("Could not remove chunks of '%s' v%s: %s", doc_name, version, e)

    def reconcile(self) -> Dict[str, int]:
        """Repair state left by a crashed process (API or worker startup).

        For every document with a ``running`` run or with index entries that
        are not its active version, and only while no other process holds the
        document's lock (holding it means "working on it right now"): mark its
        running runs failed and remove uncommitted versions, chunks of deleted
        documents, and legacy chunks of documents that now have a registered
        version. Legacy chunks of never-registered documents are kept.
        """
        lineage, registry = self._lineage_store(), self._registry()
        indexed: Dict[str, set] = {}
        for doc_name, version in self._retriever.get_indexed_versions():
            indexed.setdefault(doc_name or "", set()).add(version)
        snapshot = registry.active_versions()

        def orphans_of(doc_name: str, active: Dict[str, int]) -> set:
            current = active.get(unicodedata.normalize("NFC", doc_name))
            versions = indexed.get(doc_name, set())
            if current is None:
                return {v for v in versions if v is not None}
            return {v for v in versions if v != current}

        candidates = lineage.running_doc_names() | {d for d in indexed if orphans_of(d, snapshot)}
        stale = removed = 0
        for doc_name in sorted(candidates):
            with registry.try_document_lock(unicodedata.normalize("NFC", doc_name)) as locked:
                if not locked:
                    continue  # another process is ingesting it right now
                stale += lineage.fail_stale_runs(doc_name)
                # Re-read under the lock: a version may have been committed since the snapshot.
                latest = registry.latest_active(unicodedata.normalize("NFC", doc_name))
                active = {unicodedata.normalize("NFC", doc_name): latest.version} if latest else {}
                for version in orphans_of(doc_name, active):
                    self._safe_delete_version(doc_name, version)
                    removed += 1
        if stale or removed:
            logger.warning("Ingestion reconcile: %d stale run(s) failed, %d orphan version(s) removed",
                           stale, removed)
        return {"stale_runs": stale, "orphan_versions": removed}

    def _extract_and_chunk(self, path: Path, doc_name: str, original_filename: Optional[str]):
        try:
            pages = extract_pages_from_document(str(path), ocr_engine=self._ocr_engine)
        except Exception as e:
            raise DocumentExtractionError(
                f"Corrupted or unreadable document '{original_filename}': {e}"
            ) from e

        errors = [p["error"] for p in pages if p.get("error")]
        if errors and not any(p.get("text", "").strip() for p in pages):
            raise DocumentExtractionError(
                f"Failed to extract text from '{original_filename}': {errors[0]}"
            )
        for p in pages:
            p["doc_name"] = doc_name

        tokenizer = getattr(self._embedding_model, "tokenizer", None)
        max_tokens = get_chunk_token_limit(
            getattr(self._embedding_model, "max_seq_length", None),
            settings.chunk_size_tokens,
        )
        chunks = chunk_document(
            pages,
            chunk_size=settings.chunk_size,
            chunk_overlap=settings.chunk_overlap,
            tokenizer=tokenizer,
            max_tokens=max_tokens,
            overlap_tokens=settings.chunk_overlap_tokens,
        )
        return pages, chunks

    def _switch_live(self, doc_name: str, archive_path: Path, previous: Optional[DocumentVersion]) -> None:
        """After commit: drop the replaced version's chunks and serve the new bytes."""
        # Previous registered version, or chunks indexed before versioning existed.
        self._retriever.delete_by_doc_version(doc_name, previous.version if previous else None)

        upload_dir = self._get_upload_dir()
        served = self._resolve_file(doc_name) or (upload_dir / doc_name)
        tmp = upload_dir / f".{uuid.uuid4().hex[:12]}.swap"
        try:
            shutil.copyfile(archive_path, tmp)
            os.replace(tmp, served)
            if served.name != doc_name:
                # A differently-normalized name on disk: store under the NFC name.
                os.replace(served, upload_dir / doc_name)
        finally:
            tmp.unlink(missing_ok=True)

    def list_documents(self) -> List[FileSummary]:
        """List uploads that are actually indexed in the active vector store.

        Read-only: orphan files or transient upload temporaries are skipped,
        never deleted — cleanup belongs to a maintenance/reindex job.
        """
        upload_dir = self._get_upload_dir()

        active_docs = self._retriever.get_indexed_doc_names() if self._retriever is not None else set()
        active_docs_norm = {unicodedata.normalize("NFC", d) for d in active_docs}
        owners = self._connectors.connector_doc_names() if self._connectors is not None else {}

        files: List[FileSummary] = []
        for f in sorted(upload_dir.iterdir(), key=lambda p: p.name.lower()):
            if f.is_file() and not f.name.startswith("."):
                norm_name = unicodedata.normalize("NFC", f.name)
                if norm_name not in active_docs_norm:
                    # Never delete from a GET request: a transient vector-store error
                    # or a collection rebuild must not wipe the raw uploads.
                    continue

                stat = f.stat()
                files.append(
                    FileSummary(
                        filename=norm_name,
                        size_bytes=stat.st_size,
                        uploaded_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                        file_type=f.suffix.lower(),
                        connector=owners.get(norm_name),
                    )
                )
        return files

    def find_document_path(self, filename: str) -> Path:
        """Resolve a stored document to a safe on-disk path for serving.

        Raises :class:`NotFoundError` for path-traversal attempts, unknown
        names, and anything escaping the upload directory.
        """
        raw_name = Path(filename).name
        if not raw_name or raw_name in {".", ".."}:
            raise NotFoundError("File not found")

        safe_filename = unicodedata.normalize("NFC", raw_name)
        upload_dir = self._get_upload_dir()
        file_path = (upload_dir / safe_filename).resolve()

        if not file_path.is_file():
            file_path = None
            for cand in upload_dir.iterdir():
                if cand.is_file() and unicodedata.normalize("NFC", cand.name) == safe_filename:
                    file_path = cand.resolve()
                    break

        if file_path is None or not file_path.is_file() or not file_path.is_relative_to(upload_dir.resolve()):
            raise NotFoundError("File not found")
        return file_path

    def document_history(self, filename: str) -> List[DocumentVersion]:
        """Version history (hash, quality, lifecycle) of one document."""
        safe_filename = unicodedata.normalize("NFC", Path(filename).name)
        history = self._registry().history(safe_filename)
        if not history:
            raise NotFoundError("Document has no registered versions")
        return history

    def ingestion_metrics(self) -> RegistrySummary:
        """Aggregate ingestion health across all active documents."""
        return self._registry().summary()

    def delete_document(self, filename: str) -> Dict[str, Any]:
        """Delete an uploaded document everywhere (refused for connector documents)."""
        safe_filename = unicodedata.normalize("NFC", Path(filename).name)
        self._ensure_not_connector_owned(safe_filename)
        file_existed = self._resolve_file(safe_filename) is not None
        deleted_chunks = self.remove_document(safe_filename)
        return {
            "status": "success",
            "filename": safe_filename,
            "file_deleted": file_existed,
            "chunks_removed": deleted_chunks,
            "message": f"Đã xoá hoàn toàn tài liệu '{safe_filename}' khỏi hệ thống."
        }

    def remove_document(self, doc_name: str) -> int:
        """Remove a document from vectors, BM25 and the served files; keep lineage.

        Runs under the per-document lock, so it never interleaves with an
        in-flight update (which would otherwise re-publish the document).
        Notifies ``index_changed`` so other processes drop it from BM25.
        """
        doc_name = unicodedata.normalize("NFC", doc_name)
        with self._registry().document_lock(doc_name):
            file_path = self._resolve_file(doc_name)
            deleted_chunks = self._retriever.delete_by_doc_name(doc_name) if self._retriever is not None else 0
            if file_path is not None:
                file_path.unlink(missing_ok=True)
            self._registry().mark_deleted(doc_name)
        return deleted_chunks


__all__ = ["IngestionService", "SUPPORTED_EXTENSIONS"]

# Multi-source Incremental Ingestion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Pull documents from folder / S3 (MinIO) / web sources on a schedule into the RAG index, processing only what changed, in a separate worker container queued through Postgres.

**Architecture:** Connectors list items with cheap fingerprints; a `SyncRunner` diffs them against `connector_items` and calls the existing failure-safe `IngestionService` path per changed item. A `worker` process claims `sync_jobs` with `FOR UPDATE SKIP LOCKED`. Writers `NOTIFY index_changed` on commit; the API listens and reloads the document's active-version chunks into its in-memory BM25.

**Tech Stack:** Python 3.11/3.12, FastAPI, psycopg 3 + psycopg_pool, Alembic, Qdrant server, boto3 (+ moto for tests), httpx, trafilatura, React + Vite + vitest.

**Spec:** `docs/superpowers/specs/2026-12-16-multi-source-ingestion-design.md`

## Global Constraints

- Run tests with `PYTHONPATH=$PWD .venv/bin/python -m pytest -q -p no:cacheprovider` (needs Postgres from `docker compose up -d postgres`; tests use `rag_test`). Lint: `.venv/bin/ruff check src tests scripts alembic`. Frontend: `cd frontend && npx vitest run`.
- Connector names match `^[a-z0-9-]{1,40}$`.
- Connector `doc_name = f"{connector}__{key.replace('/', '__')}"`, NFC; web items end in `.html`.
- Failed items not retried while `attempted_fingerprint` is unchanged unless the job has `retry_failed`; unsupported extensions → `unsupported`, counted `skipped`.
- Listing error, or 0 items while the connector has active items (and `allow_empty` false) → job `failed`, nothing deleted.
- Web: same host only, robots.txt respected, ≤ 1 request/second, `max_pages` default 200, sitemap index followed one level.
- Stale job: `running` with `heartbeat_at` older than 5 minutes → `failed` ("worker lost"). Heartbeat every 30 s; worker poll ~5 s.
- Secrets only from env vars named by `config.credentials_env` (`<PREFIX>_ACCESS_KEY`, `<PREFIX>_SECRET_KEY`); never stored, returned or logged.
- Worker refuses to start without `QDRANT_URL`.
- Connector document `DELETE /api/v1/files/{name}` and same-name upload → 409.
- Identity config fields (`path`, `bucket`, `prefix`, `endpoint_url`, `sitemap_url`, `urls`) not PATCHable → 422.
- Do not modify the user's uncommitted `docs/BUILD_PROCESS.md`. Do not push without asking.

## Review Focus

1. Concurrent UI upload / API startup reconcile while the worker is mid-ingest of a document — the reconcile must skip documents whose advisory lock is held, and the upload must not clobber a connector document.
2. NOTIFY delivered while the previous version's chunks are still in Qdrant — BM25 must end up with exactly the active version's chunks (no v1+v2 mix, no missing doc).
3. Source temporarily unreachable / returns an empty listing / S3 credentials wrong — job `failed`, zero deletions, next healthy sync recovers.
4. Worker killed mid-job (container restart) — job becomes `failed` after 5 min, the next schedule enqueues fine, orphaned chunks are reconciled.
5. Unicode keys (Vietnamese file names, NFD from macOS folders) and keys with `/` — stable `doc_name`, no duplicate document per sync.

---

### Task 1: Schema 0003 and ConnectorStore

**Files:**
- Create: `alembic/versions/0003_connectors.py`, `src/storage/connector_store.py`
- Modify: `src/models.py` (connector models)
- Test: `tests/test_connector_store.py`

**Interfaces:**
- Produces (`src/models.py`): `Connector(id:int, name:str, kind:Literal['folder','s3','web'], config:dict, schedule_minutes:Optional[int], enabled:bool, created_at:str, last_synced_at:Optional[str])`; `ConnectorItem(connector_id, item_key, doc_name, fingerprint:Optional[str], attempted_fingerprint:Optional[str], sha256:Optional[str], status:Literal['active','deleted','failed','unsupported'], last_error:Optional[str])`; `SyncJob(id:UUID, connector_id:int, kind:Literal['sync','delete'], trigger:Literal['schedule','manual'], retry_failed:bool, status:Literal['queued','running','succeeded','partial','failed'], counts:dict, error:Optional[str], queued_at, started_at, finished_at, heartbeat_at)`.
- Produces (`ConnectorStore(pool)`): `create(name, kind, config, schedule_minutes, enabled=True) -> Connector` (raises `ConflictError` on live duplicate name); `get(id) -> Optional[Connector]` (excludes soft-deleted); `list() -> List[Connector]`; `update(id, *, enabled=None, schedule_minutes=None, config_patch=None) -> Connector`; `soft_delete(id)`; `items(connector_id) -> Dict[str, ConnectorItem]`; `upsert_item(connector_id, item_key, doc_name, **fields)`; `owner_of(doc_name) -> Optional[str]` (connector name if an active/failed item has that doc_name); `enqueue(connector_id, kind, trigger, retry_failed) -> Optional[SyncJob]` (None when one is already queued/running); `enqueue_due(now) -> int`; `claim(worker_id) -> Optional[SyncJob]`; `heartbeat(job_id)`; `finish(job_id, status, counts, error=None)`; `fail_stale(older_than_s=300) -> int`; `job(id)`; `jobs(connector_id, limit, offset) -> (List[SyncJob], total)`.

- [ ] **Step 1: Write failing tests** — `test_create_and_duplicate_name` (second create same name → `ConflictError`; after `soft_delete` the name is reusable); `test_enqueue_one_active_job_per_connector` (second `enqueue` → None; after `finish` → new job); `test_claim_skip_locked` (two threads call `claim` on 1 queued job → exactly one gets it, status `running`, `started_at` set); `test_enqueue_due_respects_schedule` (connector `schedule_minutes=10`, last finished 11 min ago → 1 job; 5 min ago → 0; disabled → 0; manual-only → 0); `test_fail_stale` (running job with heartbeat 6 min old → `failed`, error contains "worker lost"); `test_owner_of`; `test_migration_downgrade_upgrade` (downgrade to 0002 and back works).
- [ ] **Step 2: Run** `pytest tests/test_connector_store.py -q` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement** migration per spec "Data model" (+ `ingestion_runs.sync_job_id UUID REFERENCES sync_jobs(id)`; partial unique index `ON sync_jobs(connector_id) WHERE status IN ('queued','running')`; partial unique `ON connectors(name) WHERE deleted_at IS NULL`) and `ConnectorStore` with plain SQL. `enqueue`/`enqueue_due` use `INSERT … ON CONFLICT DO NOTHING RETURNING`.
- [ ] **Step 4: Run** the test file and the full suite — Expected: PASS.
- [ ] **Step 5: Commit** `feat(connectors): schema and connector/job store`.

### Task 2: Ingestion entry point, ownership, NOTIFY, lock-aware reconcile

**Files:**
- Modify: `src/application/ingestion_service.py`, `src/storage/document_registry.py`, `src/storage/lineage_store.py`, `src/api/routers/*` (upload/delete error mapping if needed)
- Test: `tests/test_connector_ingestion.py`

**Interfaces:**
- Consumes: `ConnectorStore.owner_of` (Task 1).
- Produces: `IngestionService(…, connectors: Optional[ConnectorStore] = None)`; `IngestionService.ingest_connector_item(doc_name: str, path: Path, source_type: str, uri: str, sync_job_id: UUID, parent_run_id: Optional[UUID] = None) -> UploadResponse` (no size limit, no cross-name dedup, archive + `_process_stored_file`); `IngestionService.remove_document(doc_name: str) -> int` (lock + delete chunks + served file + `mark_deleted` + notify; used by both `delete_document` and sync); `LineageStore.start_run(doc_name, source_id, sync_job_id=None)`; `DocumentRegistry.notify_index_changed(conn, doc_name)` called inside `commit_version` and `mark_deleted` transactions (`SELECT pg_notify('index_changed', %s)`); `DocumentRegistry.try_document_lock(doc_name) -> ContextManager[bool]`; `DocumentOwnedByConnectorError(DomainError)` → HTTP 409.

- [ ] **Step 1: Write failing tests** — `test_connector_item_links_run_to_job` (run row has `sync_job_id`); `test_connector_item_ignores_size_limit` (MAX_UPLOAD_MB tiny, still ingested); `test_upload_and_delete_refused_for_connector_doc` (409 via TestClient, error names the connector); `test_upload_dedup_ignores_connector_docs` (upload same bytes under another name → new document, not `already_exists`); `test_commit_and_delete_notify` (a LISTEN connection receives `index_changed` payload `doc_name` after commit and after `remove_document`, and nothing for a rolled-back failure); `test_reconcile_skips_locked_document` (hold `document_lock("a.txt")` in another thread with an uncommitted v2 chunk + running run → `reconcile()` leaves both; after release → cleaned).
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.** `reconcile` iterates per document under `try_document_lock` (pg_try_advisory_lock on a dedicated connection); `fail_stale_runs` takes the set of doc names to touch.
- [ ] **Step 4: Run** file + full suite — Expected: PASS.
- [ ] **Step 5: Commit** `feat(ingestion): connector entry point, ownership guard, index_changed notify`.

### Task 3: API keeps BM25 in step (LISTEN)

**Files:**
- Create: `src/application/index_listener.py`
- Modify: `src/vector_store/qdrant_store.py`, `src/retrieval/bm25.py`, `src/retrieval/hybrid.py`, `src/api/main.py`
- Test: `tests/test_index_listener.py`

**Interfaces:**
- Consumes: `index_changed` notifications (Task 2), `DocumentRegistry.latest_active`.
- Produces: `QdrantVectorStore.chunks_for(doc_name: str, version: Optional[int]) -> List[DocumentChunk]` (scroll with filter); `BM25Retriever.replace_document(doc_name: str, chunks: List[DocumentChunk])` (atomic swap under its lock); `IndexChangeListener(conninfo, registry, vector_store, bm25, on_reconnect: Callable[[], None])` with `start()`/`stop()`/`handle(doc_name)`; on (re)connect calls `on_reconnect` (full BM25 rebuild via existing `_seed_bm25_retriever` tier 1).

- [ ] **Step 1: Write failing tests** — `test_handle_loads_only_active_version` (Qdrant `:memory:` holds v1 and v2 chunks, registry active v2 → BM25 has only v2 texts); `test_handle_drops_deleted_document`; `test_listener_end_to_end` (start listener, commit a version from another connection → within 5 s BM25 `search` finds a word from it); `test_reconnect_triggers_rebuild` (kill the listener connection via `pg_terminate_backend` → `on_reconnect` called).
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement** listener thread (`conn.notifies(timeout=…)` loop, reconnect with backoff); wire start/stop into `main.py` lifespan.
- [ ] **Step 4: Run** file + full suite — Expected: PASS.
- [ ] **Step 5: Commit** `feat(retrieval): reload bm25 from index_changed notifications`.

### Task 4: Connector interface, naming, folder connector

**Files:**
- Create: `src/connectors/__init__.py`, `src/connectors/base.py`, `src/connectors/folder.py`, `src/connectors/registry.py`
- Test: `tests/test_connectors_folder.py`

**Interfaces:**
- Produces: `ItemRef(key: str, fingerprint: str, display_name: str, uri: str, size: Optional[int])`; `FetchResult(fingerprint: str, not_modified: bool = False)`; `Connector` Protocol: `kind: str`, `list_items() -> Iterator[ItemRef]`, `fetch(item: ItemRef, dest: Path, previous_fingerprint: Optional[str] = None) -> FetchResult` (folder/S3 ignore `previous_fingerprint`); `doc_name_for(connector_name: str, key: str) -> str`; `validate_name(name) -> str` (raises `ValueError`); `FolderConnector(root: Path)` with config `{"path": "<relative to SOURCES_ROOT>"}`; `build_connector(connector: Connector-model) -> Connector` in `registry.py`; `IDENTITY_FIELDS: Dict[kind, set]`.

- [ ] **Step 1: Write failing tests** — `test_doc_name_for` (`("docs","a/b/c.pdf") → "docs__a__b__c.pdf"`; NFD input → NFC output; rejects `..` segments); `test_folder_lists_recursively_with_fingerprint` (fingerprint changes after rewrite, not after `touch` of another file; hidden files and dirs skipped); `test_folder_path_must_stay_under_sources_root` (`../etc` → `ValueError`); `test_folder_fetch_copies_bytes`.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.** `settings.sources_root` (default `data/sources`, `/sources` in compose).
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(connectors): interface and folder connector`.

### Task 5: S3 connector

**Files:**
- Create: `src/connectors/s3.py`
- Modify: `pyproject.toml` (`boto3`; dev: `moto[s3]`)
- Test: `tests/test_connectors_s3.py`

**Interfaces:**
- Produces: `S3Connector(bucket: str, prefix: str = "", endpoint_url: Optional[str] = None, credentials_env: Optional[str] = None, region: str = "us-east-1")`; fingerprint = ETag (quotes stripped); `uri = f"s3://{bucket}/{key}"`; `key` passed to `doc_name_for` is relative to `prefix`.

- [ ] **Step 1: Write failing tests** (moto `mock_aws`) — `test_lists_with_etag_and_pagination` (1,100 objects → all listed); `test_prefix_scoping`; `test_fetch_downloads`; `test_missing_credentials_env_raises_without_leaking` (error message has no secret value); `test_folder_markers_skipped` (keys ending in `/`).
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement** with `boto3.client("s3", …)` paginator.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(connectors): s3-compatible connector`.

### Task 6: Web connector and HTML extraction

**Files:**
- Create: `src/connectors/web.py`
- Modify: `src/ingestion/document_extractor.py`, `src/application/ingestion_service.py` (`.html` in `SUPPORTED_EXTENSIONS`), `pyproject.toml` (`trafilatura`)
- Test: `tests/test_connectors_web.py`, `tests/test_html_extraction.py`

**Interfaces:**
- Produces: `WebConnector(sitemap_url: Optional[str] = None, urls: Optional[List[str]] = None, max_pages: int = 200, min_interval_s: float = 1.0, client: Optional[httpx.Client] = None, user_agent: str = "agentic-rag-ingest/1.0")`; `list_items` yields one `ItemRef` per allowed URL with `fingerprint=""` (unknown until fetched); `fetch(item, dest, previous_fingerprint)` does a conditional GET (`If-None-Match`/`If-Modified-Since` built from `previous_fingerprint`) and returns `FetchResult(fingerprint=etag or last-modified or sha256(body), not_modified=(status == 304))`. Extractor: `.html` → `[{"page_number": 1, "text": trafilatura.extract(html) or ""}]`.

- [ ] **Step 1: Write failing tests** (`httpx.MockTransport`) — `test_sitemap_and_index_followed_one_level`; `test_other_hosts_dropped`; `test_robots_disallow_respected`; `test_max_pages_cap`; `test_conditional_get_304_not_modified` (sends `If-None-Match`); `test_rate_limit` (inject a fake clock: 3 fetches take ≥ 2 s of clock); `test_html_extraction_main_text` (nav/footer text absent, article text present).
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.** Note for Task 7: an empty listed fingerprint means "ask the source": the runner calls `fetch(item, dest, previous_fingerprint=stored.fingerprint)` and treats `not_modified` as unchanged.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(connectors): web connector with html extraction`.

### Task 7: SyncRunner

**Files:**
- Create: `src/application/sync_runner.py`
- Modify: `src/lineage/openlineage_emitter.py`
- Test: `tests/test_sync_runner.py`

**Interfaces:**
- Consumes: Tasks 1, 2, 4–6.
- Produces: `SyncRunner(store: ConnectorStore, ingestion: IngestionService, emitter: LineageEmitter, build=build_connector)`; `run(job: SyncJob) -> Tuple[str, dict]` (status, counts) for `kind == 'sync'`; `delete_connector(job: SyncJob)` for `kind == 'delete'`. Emitter gains `sync_started(job_id, connector_name)`, `sync_completed(job_id, connector_name, counts)`, `sync_failed(job_id, connector_name, error)`; `run_started(..., parent_run_id: Optional[UUID] = None)` adds the OpenLineage `parent` run facet (job namespace/name `sync_<connector>`).

- [ ] **Step 1: Write failing tests** (folder connector over `tmp_path`, `MemoryRetriever` from `tests/test_ingestion_resilience.py` moved to `tests/helpers.py`) — `test_first_sync_adds_all`; `test_second_sync_unchanged_no_fetch` (spy on `fetch`: 0 calls; status `succeeded`); `test_modified_file_new_version_only_that_doc`; `test_same_bytes_new_mtime_is_unchanged` (fetch once, no new version, fingerprint updated); `test_removed_file_deleted`; `test_listing_error_fails_without_deleting`; `test_empty_listing_guard` (+ `allow_empty` allows it); `test_failed_item_not_retried_until_changed` (corrupt `.pdf`: 1st sync `partial`/failed=1; 2nd scheduled sync `succeeded`/skipped=1, no fetch; manual `retry_failed` job fetches again); `test_unsupported_extension_skipped`; `test_drift_repair` (remove document via registry/retriever directly → next sync re-ingests despite same fingerprint); `test_delete_job_removes_all_docs_and_soft_deletes`; `test_runs_link_to_job_and_parent_facet` (fake emitter records `parent_run_id == job.id`).
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement** per spec "Sync algorithm"; one temp dir per job; per-item try/except; counts dict always has all six keys.
- [ ] **Step 4: Run** file + full suite — Expected: PASS.
- [ ] **Step 5: Commit** `feat(sync): incremental sync runner`.

### Task 8: Worker process

**Files:**
- Create: `src/worker/__init__.py`, `src/worker/__main__.py`, `src/worker/loop.py`
- Test: `tests/test_worker_loop.py`

**Interfaces:**
- Consumes: `ConnectorStore` (Task 1), `SyncRunner` (Task 7), `IngestionService.reconcile` (Task 2).
- Produces: `Worker(store, runner, worker_id: str, poll_s: float = 5.0, heartbeat_s: float = 30.0)`; `tick() -> bool` (fail_stale → enqueue_due → claim → run with heartbeat thread → finish; True if a job ran); `run_forever(stop: threading.Event)`; `__main__` builds models/retriever like the API (shared builder extracted from `main.py` into `src/application/bootstrap.py`), requires `QDRANT_URL`, calls `reconcile()` once, handles SIGTERM by finishing the current item and marking the job `failed` ("worker stopped").

- [ ] **Step 1: Write failing tests** — `test_tick_runs_queued_job_and_records_counts`; `test_two_workers_never_run_same_job` (two `Worker`s over the same store, 3 queued jobs on 3 connectors, threads → each job run exactly once); `test_heartbeat_updates_while_running` (runner sleeps 0.3 s with `heartbeat_s=0.1` → heartbeat_at advanced); `test_runner_exception_marks_job_failed`; `test_main_refuses_without_qdrant_url`.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** file + full suite — Expected: PASS.
- [ ] **Step 5: Commit** `feat(worker): job loop with skip-locked claiming and heartbeat`.

### Task 9: Connectors API

**Files:**
- Create: `src/api/routers/connectors.py`, `src/application/connector_service.py`
- Modify: `src/api/routes.py`, `src/api/dependencies.py`, `src/models.py`, `src/application/ingestion_service.py` (`FileSummary.connector`)
- Test: `tests/test_connectors_api.py`

**Interfaces:**
- Consumes: Tasks 1, 4.
- Produces endpoints per spec "API": `POST/GET /api/v1/connectors`, `PATCH/DELETE /api/v1/connectors/{id}`, `POST /api/v1/connectors/{id}/sync`, `GET /api/v1/connectors/{id}/jobs`, `GET /api/v1/sync-jobs/{id}`. `ConnectorCreate(name, kind, config, schedule_minutes=None, enabled=True)`; response `ConnectorOut` = connector + `last_job: Optional[SyncJob]` + (create only) `item_count`. `FileSummary` gains `connector: Optional[str]`.

- [ ] **Step 1: Write failing tests** — `test_create_validates_and_counts_items` (folder with 2 files → 201, `item_count == 2`; bad name → 422; unreachable source → 422 with reason); `test_config_never_contains_secrets` (S3 connector response has `credentials_env` only); `test_patch_identity_field_rejected` (422) and `test_patch_schedule_ok`; `test_sync_now_queues_retry_failed_job` (202; second call 409; disabled → 409); `test_delete_queues_delete_job` (202; 409 while a job is active); `test_jobs_pagination`; `test_files_list_shows_connector`.
- [ ] **Step 2: Run** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** file + full suite — Expected: PASS.
- [ ] **Step 5: Commit** `feat(api): connectors and sync job endpoints`.

### Task 10: Sources tab in the UI

**Files:**
- Create: `frontend/src/components/layout/sidebar/SourcesPanel.tsx`, `frontend/src/components/layout/sidebar/SourcesPanel.test.tsx`
- Modify: `frontend/src/api/client.ts`, `frontend/src/types/index.ts`, `frontend/src/components/layout/sidebar/SidebarTabs.tsx`, `frontend/src/components/layout/Sidebar.tsx`, `frontend/src/components/layout/sidebar/DocumentsPanel.tsx` (connector badge, no delete button for connector docs)

**Interfaces:**
- Consumes: Task 9 endpoints.
- Produces: `api.listConnectors()`, `api.syncConnector(id)`; tab "Nguồn" listing name, kind, schedule ("thủ công" when null), last sync time, status badge and counts (`+added ~updated −deleted ✕failed`), "Sync ngay" button (disabled while queued/running or disabled connector); polls every 3 s while any job is queued/running.

- [ ] **Step 1: Write failing tests** (vitest + Testing Library, mocked client) — renders rows and counts; button calls `syncConnector` and shows running state; 409 shows the error text; polling stops when no job is active; connector documents show a badge and no delete button.
- [ ] **Step 2: Run** `cd frontend && npx vitest run src/components/layout/sidebar` — Expected: FAIL.
- [ ] **Step 3: Implement** following existing panel styles.
- [ ] **Step 4: Run** full `npx vitest run` and `npm run build` — Expected: PASS.
- [ ] **Step 5: Commit** `feat(ui): sources tab with sync status`.

### Task 11: Compose, demo seed, docs, end-to-end

**Files:**
- Modify: `docker-compose.yml`, `.env.example`, `README.md`, `TECHNICAL_DOCUMENTATION.md`, `.github/workflows/*.yml` (dev deps)
- Create: `scripts/seed_connectors.py`, `data/sources/demo/.gitkeep`

**Interfaces:**
- Consumes: everything above.
- Produces: services `minio` (`minio/minio` pinned tag, :9000/:9001, volume `minio-data`, creds from `MINIO_ROOT_USER`/`MINIO_ROOT_PASSWORD` with dev defaults), `minio-init` (`minio/mc`, creates bucket `rag-docs`), `worker` (same image, `command: python -m src.worker`, env like `api` + `SOURCES_ROOT=/sources`, mounts `./data/uploads`, HF cache, `./data/sources:/sources:ro`; depends on migrate/qdrant/minio-init). `scripts/seed_connectors.py` creates `demo-folder`, `minio-docs` (`credentials_env: MINIO`, schedule 15) and one web sitemap connector (pick a small public site whose robots.txt allows it; schedule 60) via the API, idempotent.

- [ ] **Step 1: Write failing test** — `tests/test_seed_connectors.py::test_seed_idempotent` (against TestClient: run twice → 3 connectors).
- [ ] **Step 2: Run** — Expected: FAIL. **Step 3:** implement seed + compose + docs. **Step 4:** run test + full suite + `docker compose config -q` — Expected: PASS.
- [ ] **Step 5: Manual end-to-end** (record results in the ledger): `docker compose up -d --build`; seed; put 2 PDFs into MinIO; sync → added 2; sync again → unchanged 2, 0 downloads in worker log; replace one object → updated 1 and the answer lineage shows the sync job; delete one → deleted 1 and it disappears from `/files` and from BM25 search; `docker compose stop minio` + sync → failed, nothing deleted; start minio + sync → succeeded. Query during a sync answers normally.
- [ ] **Step 6: Commit** `feat(infra): minio and worker services, demo connectors, docs`.

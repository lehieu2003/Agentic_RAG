# Multi-source incremental ingestion — design

Date: 2026-12-16 · Area 2 of the "AI Data Engineer" upgrade (area 1: Postgres + data lineage, merged).

## Intent

Today documents enter the system one way: a person uploads a file in the UI. Area 2 turns ingestion into a
pipeline that **pulls documents from several sources on a schedule and processes only what changed** —
new, modified, deleted. It is the part of the project that answers the JD lines about ingesting
unstructured data from multiple sources, incremental loads and keeping AI data fresh, and gives the
owner a concrete interview story: "a document changes at the source; within minutes the RAG index
has the new version, only that document was re-embedded, and lineage shows which sync brought it in."

## Goals

1. Three source kinds, behind one connector interface:
   - **folder** — a directory mounted into the worker (demo-friendly);
   - **s3** — any S3-compatible bucket; **MinIO** runs in `docker compose` as the local data lake;
   - **web** — a list of URLs or a `sitemap.xml` (HTML pages).
2. **Incremental sync**: each sync lists the source, compares with what the last sync saw, and only
   downloads, re-hashes and re-ingests items whose fingerprint changed. Items gone from the source
   are removed from the index.
3. **Separate `worker` container** runs syncs; the API only declares sources, queues "sync now" and
   reports status. Queries are never slowed by ingestion work in the API process.
4. **Postgres as the job queue** (`SELECT … FOR UPDATE SKIP LOCKED`), no extra broker.
5. Every sync is a recorded **sync job** with counts (added / updated / unchanged / deleted / failed),
   and every document ingested by it links to it in lineage.
6. A small UI page to see sources, trigger a sync and read the last job's counts.

## Non-goals

- OAuth sources (Google Drive, Notion, Confluence). The connector interface must make them addable later.
- Push/real-time change events (S3 bucket notifications, inotify, webhooks). Polling only.
- Moving the existing upload path into the worker: UI uploads keep being processed by the API as today.
- Kafka / RabbitMQ / Celery (decision: Postgres queue, see Approaches).
- Per-user permissions on sources; multi-tenant anything.
- Pipeline health dashboards and alerting (area 3). This area only records the numbers.

## Anti-goals (would make it a failure even if it "works")

- A source that is temporarily unreachable or returns an empty listing **wipes its documents from
  the index**.
- A sync with no changes at the source re-downloads or re-embeds anything (folder and S3 must
  download zero bytes; web may issue conditional GETs only).
- A query answered during or after a sync misses chunks the sync indexed (the API's in-memory BM25
  gets out of step with Qdrant), or returns chunks of a document the sync deleted.
- Source credentials stored in Postgres, returned by the API, or written to logs.
- The API's startup reconcile, or a second process, deleting the work of a sync in progress.

## Constraints

- Builds on area 1: per-version failure-safe switch-over (`IngestionService._process_stored_file`),
  per-document advisory lock (`DocumentRegistry.document_lock`, dedicated connection), `sources`,
  `ingestion_runs`, `document_versions`, OpenLineage emitter, `FileArchive`.
- `doc_name` is the document identity everywhere (Qdrant payload, BM25, registry, served file name in
  `UPLOAD_DIR`, `/api/v1/files/{name}`), and it is a **flat file name** (code applies `Path(x).name`).
- Qdrant must run in **server mode** for API + worker to share it (embedded mode takes a file lock).
  The worker refuses to start without `QDRANT_URL`.
- Containers run models on CPU; the worker loads the embedding model (~2 GB RAM) in addition to the API.
- Postgres 16, psycopg 3, Alembic; Python 3.11 image; tests run against `rag_test` (TEST_DATABASE_URL).

## Approaches considered

| | A. Scheduler inside the API (APScheduler) | **B. Worker container + Postgres queue (chosen)** | C. Airflow / Dagster |
|---|---|---|---|
| Moving parts | none new | one container, same image | scheduler, webserver, metadata DB |
| Queries during sync | compete for CPU with embedding | unaffected | unaffected |
| Fit | quick but couples serving and ingestion | ingestion/serving split, interview-relevant | duplicates the owner's existing Airflow project |

Queue choice inside B: Postgres `SKIP LOCKED` instead of a broker. Job volume is tens per day; the job
row, the document runs and the lineage commit in the same database, so a job can't be "done" in the
broker while Postgres disagrees; status is one SQL query. A broker earns its place at thousands of
messages per second or many consumers of one event stream — not here.

The owner picked B, with folder + S3 (MinIO) + web as the first three sources.

## Design

### Document identity for connector documents

Connector documents need names that cannot collide across sources and stay flat file names.
Rule: `doc_name = "<connector name>__<item key with '/' replaced by '__'>"`, NFC-normalized, keeping
the item's extension; web items get a name from the URL path plus `.html`
(e.g. `docs-site__guide__install.html`). Connector names are restricted to `[a-z0-9-]{1,40}`.
Uploads keep their plain file names. (Builder: exact escaping of other unsafe characters is yours.)

### Data model (Alembic `0003_connectors`)

- `connectors` — `id`, `name` (unique among non-deleted rows: partial unique index
  `WHERE deleted_at IS NULL`), `kind` (`folder`|`s3`|`web`), `config` JSONB (no secrets),
  `schedule_minutes` (NULL = manual only), `enabled`, `created_at`, `last_synced_at`, `deleted_at`
  (soft delete, so `sync_jobs` and lineage keep pointing at a real row).
- `connector_items` — the state incremental sync compares against: `connector_id`, `item_key`,
  `doc_name` UNIQUE, `fingerprint` (of the last *successfully ingested* content), `sha256`,
  `attempted_fingerprint` (of the last attempt, success or not), `status`
  (`active`|`deleted`|`failed`|`unsupported`), `last_error`, `first_seen_at`, `last_seen_at`;
  UNIQUE(`connector_id`, `item_key`).
- `sync_jobs` — `id` UUID (also an OpenLineage run id), `connector_id`, `trigger`
  (`schedule`|`manual`), `kind` (`sync`|`delete`), `retry_failed` (bool), `status` (`queued`|`running`|`succeeded`|`partial`|`failed`), `queued_at`,
  `started_at`, `finished_at`, `heartbeat_at`, `worker_id`, `counts` JSONB
  (`added`, `updated`, `unchanged`, `deleted`, `failed`, `skipped`), `error`. `connector_id` keeps
  pointing at the soft-deleted connector. A partial unique index allows at
  most one `queued`/`running` job per connector.
- `ingestion_runs.sync_job_id` — nullable FK; NULL for UI uploads.
- `sources` rows for connector items use `source_type` = connector kind and `uri` = the item's
  canonical location (`s3://bucket/key`, `file:///sources/<name>/<path>`, the URL).

### Connector interface

```
class Connector(Protocol):
    def list_items(self) -> Iterable[ItemRef]      # key, fingerprint, display_name, size (optional)
    def fetch(self, item: ItemRef, dest: Path) -> FetchResult   # writes bytes; may return a new fingerprint
```

Fingerprint per kind — cheap to obtain without downloading content:
- folder: `mtime_ns:size`;
- s3: object `ETag` (from `ListObjectsV2`);
- web: `ETag` or `Last-Modified` from the response; `fetch` uses a conditional GET
  (`If-None-Match` / `If-Modified-Since`) and a 304 counts as unchanged.
  Pages without either header fall back to the content hash (one GET each sync — accepted).

Libraries (my call): `boto3` for S3 (works with MinIO and AWS alike); `httpx` (already a dependency)
for web; `trafilatura` to extract the main text of HTML pages; `urllib.robotparser` for robots.txt.
HTML becomes a supported extension in the extractor (one "page" per document).

Web connector rules: same-host URLs only, robots.txt respected, ≤ 1 request/second, `max_pages`
cap from config (default 200), sitemap index files followed one level.

Secrets: S3 credentials come from environment variables named in config
(`"credentials_env": "MINIO"` → `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY`); never stored or echoed.

### Sync algorithm (one job)

1. List all items. **If listing raises, or returns zero items while the connector has active items,
   fail the job before touching anything** (anti-goal 1). A connector may opt into
   `"allow_empty": true` in config.
2. For each listed item:
   - fingerprint equals the stored one → `unchanged`, bump `last_seen_at`, no download;
   - otherwise fetch to a temp file, sha256 it; same sha as stored → `unchanged` (store the new
     fingerprint); else ingest it as a new version through the existing failure-safe path
     (archive → index next to live → commit → drop previous → replace served file), with the run
     linked to the job → `added` or `updated`.
   - A failing item is recorded (`failed`, `last_error`, `attempted_fingerprint`) and the job
     continues → job status `partial`.
   - **Failed items are not retried while their fingerprint is unchanged** (`attempted_fingerprint`
     equals the listed one): they count as `skipped`, are not downloaded, and do not make the job
     `partial`. They are retried when the source changes the item, or when a job runs with
     `retry_failed` (the UI/API "sync now" sets it; scheduled jobs do not). This keeps a no-change
     sync download-free and its status `succeeded` even with a known-bad file in the source.
   - Items with an extension the extractor does not support are recorded once as `unsupported`,
     never downloaded, and counted as `skipped` — not `failed`.
3. Items stored as `active` but absent from the listing → delete the document (same code path as
   `DELETE /files/{name}`, under the document lock) → `deleted`.
4. Write counts, status, `last_synced_at`; emit OpenLineage START/COMPLETE/FAIL for the job, and
   attach a `parent` run facet (the job) to each document run it caused.

`IngestionService` gains one entry point for this (e.g. `ingest_connector_item(doc_name, path,
source_type, uri, sync_job_id)`), sharing `_process_stored_file`; upload-only checks (size limit,
cross-name content dedup) do not apply to connector items.

### Ownership of connector documents

A connector document belongs to its connector: `DELETE /api/v1/files/{name}` and UI uploads whose
name equals a connector item's `doc_name` are refused with 409 ("managed by connector X; remove it
at the source"). Upload's cross-name content dedup ignores connector documents, so a user's upload
is never recorded as a "duplicate of" something a connector may later delete. Sync also repairs
drift: an item stored `active` whose document has no active version in `document_versions` is
re-fetched and re-ingested regardless of fingerprint.

### Connector lifecycle

- **Disable** (`enabled=false`): stops scheduled jobs only; documents stay searchable; manual sync is
  refused with 409 while disabled.
- **Config changes**: fields that define *which items exist* (folder path, bucket, prefix, endpoint,
  sitemap/URL list) cannot be PATCHed — 422 with "delete and recreate the connector". Other fields
  (schedule, `max_pages`, `allow_empty`, rate limit) can.
- **Delete**: `DELETE /api/v1/connectors/{id}` queues a `delete` job (409 if a job is queued or
  running) and returns 202. The worker deletes every document of the connector (same code path as a
  source-side deletion, so BM25 is notified) and then soft-deletes the connector. The name becomes
  reusable; a new connector with the same name starts new documents at version N+1 of the old
  names' history, which is acceptable — lineage still distinguishes them by sync job and connector id.

### Worker

`python -m src.worker` in a new `worker` service (same image, `./data/uploads` and the HF cache
mounted as for `api`, plus `./data/sources:/sources:ro` for folder connectors). Loop every ~5 s:
1. enqueue `schedule` jobs for enabled connectors that are due (no active job, last finish older than
   `schedule_minutes`) — the partial unique index makes this race-free;
2. claim one `queued` job (`sync` or `delete`) with `FOR UPDATE SKIP LOCKED`, mark it `running`,
   run it, heartbeat every 30 s.
One job at a time per worker; running two workers is safe but not required.

### Keeping the API's BM25 in step

BM25 lives in the API process. After every committed switch-over or delete, the writer sends
`NOTIFY index_changed, '<doc_name>'` (in the commit transaction, so it is only delivered on commit).
The API keeps a listener connection; on a notification it looks up the document's **active version
in `document_versions`** and loads from Qdrant only the chunks with that `doc_version` (or drops the
document from BM25 when it has no active version). Filtering by the active version matters: the
notification arrives right after commit, while the previous version's chunks may still be in Qdrant
until `_switch_live` drops them. On listener reconnect the API does a
full BM25 rebuild from Qdrant, since notifications may have been missed. UI uploads already update
BM25 directly and need no change, but sending the notification from both paths keeps one rule.

### Multi-process safety (replaces area 1's single-worker assumption)

"A process is working on document X" ⇔ "X's advisory lock is held". So:
- the startup `reconcile()` (API and worker) only touches a document after `pg_try_advisory_lock`
  succeeds for it — stale `running` runs and orphan chunks of a document currently being ingested
  are left alone;
- a `running` sync job whose `heartbeat_at` is older than 5 minutes is marked `failed`
  ("worker lost") by any worker, which frees the connector for the next schedule.

### API

- `POST /api/v1/connectors` — create (validates kind-specific config; tests listing once and returns
  the item count); `GET /api/v1/connectors` — list with last job summary; `PATCH /api/v1/connectors/{id}`
  — enable/disable, schedule, non-identity config (see Connector lifecycle);
  `DELETE /api/v1/connectors/{id}` — 202, queues a `delete` job (see Connector lifecycle).
- `POST /api/v1/connectors/{id}/sync` — queue a manual job with `retry_failed=true` (409 if one is
  queued/running or the connector is disabled).
- `GET /api/v1/connectors/{id}/jobs?limit&offset`, `GET /api/v1/sync-jobs/{id}` — job status and counts.
- `GET /api/v1/files` lists connector documents too, with their connector name.

### UI

A "Nguồn dữ liệu" page: table of connectors (name, kind, schedule, enabled, last sync time, last
job status and counts) with a "Sync ngay" button and auto-refresh while a job runs. Creating and
editing connectors is done through the API in this area (the page can come later).

### Compose and demo data

- `minio` service (API :9000, console :9001, volume `minio-data`) and a one-shot `minio-init`
  (`mc`) that creates bucket `rag-docs`.
- `worker` service as above.
- Seed: a script that registers three demo connectors — folder `./data/sources/demo`, MinIO bucket
  `rag-docs`, and one small public sitemap (builder picks a site whose robots.txt allows it).
- README: how to add a source, trigger a sync and watch the counts; the "change a file → v2"
  walkthrough.

## Success criteria

1. Second scheduled sync with no source changes: folder/S3 download 0 bytes, 0 embeddings; job
   `succeeded` with only `unchanged` and `skipped` counts.
2. Edit one file in MinIO → next sync: that document is v2, everything else untouched; lineage of an
   answer citing it shows the sync job.
3. Remove a file at the source → next sync removes it from Qdrant, BM25 and `/files`.
4. Stop MinIO and sync → job `failed`, nothing deleted; start MinIO → next sync `succeeded`.
5. A query during a long sync answers at normal speed; a document the sync just added is found by
   the keyword (BM25) path within seconds.

## Testing (my call)

TDD per task. Folder connector against `tmp_path`; S3 against `moto` (in-process S3 mock); web
against `httpx.MockTransport`. Worker loop and SKIP LOCKED claiming against `rag_test` with two
threads. NOTIFY/LISTEN path with a real connection. One manual end-to-end run against MinIO in
compose before calling it done.

## Left to the builder

Module layout under `src/connectors/` and `src/worker/`; exact escaping in `doc_name`; poll intervals
(within the numbers above); the demo sitemap; UI component structure; whether the BM25 reload is
per-document or batched.

## Calls made after the builder check

Each was a gap a builder would otherwise guess; none changes what is built.
1. Failed items are not retried until the item changes or a manual sync (`retry_failed`); unsupported
   files are `unsupported`/`skipped`, never `failed`.
2. Connector documents are owned by their connector: file delete and same-name upload get 409;
   upload dedup ignores them; sync re-ingests items whose active version vanished.
3. BM25 reload filters by the active version from `document_versions`; one notification per commit.
4. Connector delete is a worker `delete` job; connectors are soft-deleted; the name is reusable.
5. Disable stops the schedule only; identity-defining config is immutable (delete and recreate).

# PostgreSQL Storage & Data Lineage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Thay SQLite bằng PostgreSQL (Alembic), ghi lineage đầy đủ từ câu trả lời → chunk → phiên bản tài liệu → nguồn, cập nhật tài liệu an toàn khi lỗi, và phát sự kiện OpenLineage sang Marquez.

**Architecture:** Một `psycopg_pool.ConnectionPool` tạo trong lifespan FastAPI, dùng chung cho `SessionStore`, `DocumentRegistry` và `LineageStore` mới (SQL thuần). Postgres là bản ghi gốc của chunk; Qdrant là chỉ mục phục vụ, ID điểm gắn phiên bản để hai phiên bản cùng tồn tại trong lúc cập nhật. OpenLineage là emitter tuỳ chọn, không bao giờ chặn luồng nạp.

**Tech Stack:** PostgreSQL 16, psycopg 3 (`psycopg[binary]`, `psycopg_pool`), Alembic (migration SQL thuần), `openlineage-python`, Marquez, Docker Compose (OrbStack), pytest trên Postgres thật.

**Spec:** `docs/superpowers/specs/2026-12-16-postgres-lineage-design.md`

## Global Constraints

- Không ORM; SQL thuần qua psycopg 3. Migration viết bằng `op.execute(...)`.
- Không còn SQLite trong `src/` sau Task 3 (`grep -rn sqlite3 src` rỗng). Bỏ `session_db_path`, `document_registry_path`.
- `database_url` mặc định `postgresql://rag:rag@localhost:5432/rag`; test dùng `TEST_DATABASE_URL`, mặc định `postgresql://rag:rag@localhost:5432/rag_test`.
- `openlineage_url` rỗng = tắt; `openlineage_namespace` mặc định `agentic-rag`.
- Không đổi hình dạng response API hiện có. Định dạng thời gian giữ theo từng endpoint: session/message `YYYY-MM-DDTHH:MM:SSZ`; `document_versions.created_at` dạng `datetime.isoformat()` UTC (`+00:00`, có micro giây).
- Lỗi OpenLineage hoặc lỗi ghi lineage câu trả lời không được làm hỏng việc nạp; lỗi giữa chừng khi cập nhật không được làm mất phiên bản đang active (chunk, file phục vụ, trạng thái).
- Tên tài liệu luôn chuẩn hoá NFC trước khi ghi/đọc Postgres (như code hiện tại).
- Recall@K sau rerank không đổi so với trước khi làm (chạy lại `scripts/compare_models.py --no-judge`).
- Ruff sạch: `ruff check src tests scripts`.

## Review Focus

1. **Tên tài liệu tiếng Việt dạng NFD** (macOS upload `tài liệu máy bơm.pdf` ở dạng tổ hợp) → lineage, `.versions/`, usages phải tìm thấy như dạng NFC. Test ở Task 6.
2. **Cập nhật quay lại nội dung cũ** (A → B → A): sha của A đã có file trong `.versions/` → tạo v3 bình thường, không lỗi vì file archive đã tồn tại. Test ở Task 6.
3. **Chunk giống hệt giữa v1 và v2** (cùng `chunk_id`) → lineage câu trả lời trỏ đúng phiên bản đã dùng; rollback v2 lỗi không xoá chunk v1. Test ở Task 4 và Task 7.
4. **Payload Qdrant cũ không có `doc_version`** (chunk nạp trước mảng này) → câu trả lời vẫn ghi `answer_retrievals` với `doc_version = NULL`, `chunk_row_id = NULL`, API trả chúng ra chứ không lỗi. Test ở Task 7.
5. **Hai lần nạp cùng tên chạy song song** (hai background job) → một bên thắng, bên kia run `failed` vì `UNIQUE (doc_name, version)`, và chunk của bên thua bị dọn khỏi Qdrant. Test ở Task 6.

---

## File Structure

| File | Trách nhiệm |
|---|---|
| `docker-compose.yml` | thêm `postgres`, `migrate`, `marquez`/`marquez-web` (profile `lineage`) |
| `docker/postgres/init.sql` (mới) | tạo DB `rag`, `rag_test`, `marquez` |
| `alembic.ini`, `alembic/env.py`, `alembic/versions/0001_initial.py`, `0002_lineage.py` (mới) | schema |
| `src/storage/db.py` (mới) | pool, `run_migrations`, helper định dạng thời gian |
| `src/storage/session_store.py`, `session_queries.py`, `message_queries.py` | chuyển sang Postgres; `schema.py` bị xoá |
| `src/storage/document_registry.py` | chuyển sang Postgres; thêm `commit_version` |
| `src/storage/lineage_store.py` (mới) | sources, ingestion_runs, truy vấn lineage/usages |
| `src/storage/file_archive.py` (mới) | lưu file bất biến theo sha256 |
| `src/lineage/openlineage_emitter.py` (mới) | phát sự kiện OpenLineage |
| `src/application/ingestion_service.py` | luồng nạp/cập nhật/xoá mới + ghi lineage |
| `src/application/chat_service.py` | ghi `answer_retrievals` |
| `src/application/lineage_service.py` (mới), `src/api/routers/lineage.py` (mới) | API lineage |
| `src/retrieval/*`, `src/vector_store/qdrant_store.py` | ID điểm theo phiên bản, `delete_by_doc_version` |
| `scripts/migrate_sqlite_to_postgres.py` (mới) | chuyển dữ liệu + `--reingest` |

---

### Task 1: Nền tảng Postgres (compose, pool, Alembic 0001, fixture test, CI)

**Files:**
- Modify: `pyproject.toml` (deps: `psycopg[binary]>=3.2`, `psycopg-pool>=3.2`, `alembic>=1.13`), `src/config.py`, `.env.example`, `docker-compose.yml`, `.github/workflows/ci.yml`, `tests/conftest.py`
- Create: `docker/postgres/init.sql`, `alembic.ini`, `alembic/env.py`, `alembic/script.py.mako`, `alembic/versions/0001_initial.py`, `src/storage/db.py`
- Test: `tests/test_db_migrations.py`

**Interfaces:**
- Produces:
  - `src.storage.db.create_pool(database_url: str, min_size: int = 1, max_size: int = 10) -> psycopg_pool.ConnectionPool` (row factory `dict_row`, `open=True`)
  - `src.storage.db.run_migrations(database_url: str, revision: str = "head") -> None` và `downgrade(database_url: str, revision: str = "base") -> None` (Alembic programmatic, `sqlalchemy.url` set từ tham số; `env.py` dùng URL `postgresql+psycopg://`)
  - `src.storage.db.iso_z(dt: datetime) -> str` → `"%Y-%m-%dT%H:%M:%SZ"` UTC
  - `settings.database_url: str`, `settings.openlineage_url: str = ""`, `settings.openlineage_namespace: str = "agentic-rag"`
  - Fixtures trong `tests/conftest.py`: `db_url` (session scope: tạo DB sạch từ `TEST_DATABASE_URL` — DROP/CREATE — rồi `run_migrations`, gán `settings.database_url`), `db_pool` (session scope), `clean_db` (autouse, function scope: `TRUNCATE` mọi bảng app `RESTART IDENTITY CASCADE`, trừ `alembic_version`).
  - Schema 0001 đúng như spec §5.4 (`sessions`, `messages` với `citations JSONB`, `reasoning_steps JSONB`; `document_versions` với `quality JSONB`), cộng các index hiện có trong `src/storage/schema.py` và `document_registry.py`.

- [ ] **Step 1: Viết test migration** — `tests/test_db_migrations.py`:
  - `test_upgrade_creates_tables(db_pool)`: truy vấn `information_schema.tables` có `sessions`, `messages`, `document_versions`.
  - `test_downgrade_then_upgrade_is_clean(db_url)`: `downgrade(db_url, "base")` → bảng `sessions` không còn → `run_migrations(db_url)` → bảng có lại. (Test này phải chạy cuối hoặc tự khôi phục; đánh dấu để không phá các test khác.)
  - `test_document_versions_rejects_unknown_status(db_pool)`: insert `status='bogus'` → `psycopg.errors.CheckViolation`.
- [ ] **Step 2:** `docker compose up -d postgres` rồi chạy `pytest tests/test_db_migrations.py -v` → FAIL (`src.storage.db` chưa có).
- [ ] **Step 3: Hạ tầng.** `docker-compose.yml`: service `postgres` (`postgres:16`, user/pass/db `rag`, cổng `5432:5432`, volume `pg-data`, mount `./docker/postgres/init.sql` vào `/docker-entrypoint-initdb.d/`, healthcheck `pg_isready -U rag`); service `migrate` (build `.`, command `alembic upgrade head`, `DATABASE_URL=postgresql://rag:rag@postgres:5432/rag`, `depends_on: postgres: condition: service_healthy`); `api` thêm `DATABASE_URL` cùng giá trị và `depends_on` `migrate` (`service_completed_successfully`); bỏ `SESSION_DB_PATH`. `init.sql` tạo DB `rag_test` và `marquez` (user `marquez`/`marquez`). Dockerfile phải copy `alembic/` và `alembic.ini`.
- [ ] **Step 4: Code.** `src/storage/db.py`, `alembic/` + `0001_initial.py` (có `downgrade`), config mới, `.env.example` (`DATABASE_URL=...`). Conftest: fixture như Interfaces; nếu không kết nối được Postgres thì `pytest.exit("Postgres chưa chạy: docker compose up -d postgres", returncode=2)`.
- [ ] **Step 5:** `pytest tests/test_db_migrations.py -v` → PASS.
- [ ] **Step 6: CI.** Job `backend` thêm `services.postgres` (`postgres:16`, env `POSTGRES_USER/PASSWORD/DB=rag`, port 5432, health options), env `TEST_DATABASE_URL=postgresql://rag:rag@localhost:5432/rag_test`. (Fixture tự tạo `rag_test`, không phụ thuộc `init.sql` trong CI.)
- [ ] **Step 7: Commit** — `feat(storage): postgres foundation with alembic migrations`

---

### Task 2: SessionStore chạy trên Postgres

**Files:**
- Modify: `src/storage/session_store.py`, `src/storage/session_queries.py`, `src/storage/message_queries.py`, `src/api/main.py` (lifespan), `src/api/dependencies.py`, `tests/test_session_store.py`, `tests/test_session_api.py`
- Delete: `src/storage/schema.py`

**Interfaces:**
- Consumes: `create_pool`, `iso_z`, fixture `db_pool`.
- Produces:
  - `SessionStore(pool: ConnectionPool)`; mọi method công khai giữ nguyên tên, tham số, kiểu trả về (`create_session`, `get_session`, `list_sessions`, `delete_session`, `delete_all_sessions`, `delete_sessions`, `add_message`, `get_recent_messages`, `get_messages`). `created_at`/`updated_at` trả ra qua `iso_z`.
  - `app.state.db_pool: ConnectionPool` (tạo đầu lifespan từ `settings.database_url`, `close()` trong `finally`). `get_session_store` dùng `app.state.db_pool`.

- [ ] **Step 1: Sửa fixture test** — `test_session_store.py`: `SessionStore(db_pool)`; `test_session_api.py`: bỏ `db_path`, dùng `db_pool`. Thêm `test_timestamps_keep_z_format(db_pool)`: `created_at` khớp regex `^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$`; `test_citations_roundtrip_as_list(db_pool)`: `add_message(..., citations=[Citation(doc_name="a.pdf", page_number=2)])` → `get_messages` trả `[{"doc_name": "a.pdf", "page_number": 2}]`.
- [ ] **Step 2:** `pytest tests/test_session_store.py tests/test_session_api.py -v` → FAIL.
- [ ] **Step 3: Chuyển SQL** sang psycopg (`%s` placeholder, `Jsonb(...)` cho JSONB, `now()`), `_get_connection` dùng `pool.connection()` (commit/rollback tự động của psycopg). Thứ tự `list_sessions` (`updated_at DESC`) và `get_recent_messages` giữ như cũ. Wiring pool trong lifespan + dependencies.
- [ ] **Step 4:** `pytest tests/test_session_store.py tests/test_session_api.py tests/test_api.py -v` → PASS.
- [ ] **Step 5: Commit** — `refactor(storage): move session store to postgres`

---

### Task 3: DocumentRegistry chạy trên Postgres, bỏ SQLite

**Files:**
- Modify: `src/storage/document_registry.py`, `src/application/ingestion_service.py` (constructor + `_registry`), `src/api/dependencies.py`, `src/config.py` (bỏ `session_db_path`, `document_registry_path`), `tests/conftest.py` (bỏ `_isolated_document_registry`, `SESSION_DB_PATH`), `scripts/` nào còn tham chiếu hai setting đó
- Test: `tests/test_ingestion_versioning.py` (giữ nguyên test, chỉ dựa vào fixture mới), thêm `tests/test_document_registry.py`

**Interfaces:**
- Consumes: `db_pool`.
- Produces:
  - `DocumentRegistry(pool: ConnectionPool)`; giữ `next_version`, `latest_active`, `find_active_by_hash`, `add_version`, `mark_deleted`, `history`, `summary` (cùng chữ ký/kiểu trả). `DocumentVersion.created_at` = `created_at.isoformat()` UTC.
  - `IngestionService(retriever=None, ocr_engine=None, embedding_model=None, registry: Optional[DocumentRegistry] = None)`; `_registry()` trả `self._registry_obj`, ném `RetrievalError("Document registry not initialized.")` nếu `None`. `get_ingestion_service` truyền `DocumentRegistry(app.state.db_pool)`.

- [ ] **Step 1: Test** — `tests/test_document_registry.py`: `test_add_version_supersedes_previous(db_pool)` (v1 rồi v2 → `history` có status `["superseded", "active"]`); `test_created_at_is_isoformat_utc(db_pool)` (`datetime.fromisoformat(v.created_at).utcoffset() == timedelta(0)`); `test_quality_roundtrip(db_pool)` (`IngestionQuality(warnings=["x"], ocr_ratio=0.5)` đọc lại bằng nhau).
- [ ] **Step 2:** chạy → FAIL.
- [ ] **Step 3:** Chuyển SQL sang psycopg; `add_version` chạy trong một transaction.
- [ ] **Step 4:** `pytest tests/test_document_registry.py tests/test_ingestion_versioning.py -v` → PASS; `grep -rn sqlite3 src` → rỗng; `pytest -q` toàn bộ → PASS.
- [ ] **Step 5: Commit** — `refactor(storage): move document registry to postgres, drop sqlite`

---

### Task 4: Qdrant/BM25 theo phiên bản

**Files:**
- Modify: `src/vector_store/qdrant_store.py`, `src/retrieval/base.py`, `src/retrieval/local.py`, `src/retrieval/hybrid.py`, `src/retrieval/bm25.py`
- Test: `tests/test_vector_store.py`, `tests/test_hybrid.py`, `tests/test_bm25.py`

**Interfaces:**
- Produces:
  - ID điểm Qdrant: `uuid5(NAMESPACE_DNS, f"{chunk_id}:v{doc_version}")` khi `chunk.metadata` có `doc_version`, ngược lại `uuid5(NAMESPACE_DNS, chunk_id)` như cũ.
  - `BaseRetriever.delete_by_doc_version(doc_name: str, version: int) -> int` (mặc định `raise NotImplementedError`); cài cho `QdrantVectorStore` (filter `doc_name` ∈ {NFC, NFD} AND `metadata.doc_version == version`), `LocalRetriever`, `BM25Retriever` (lọc `c.metadata.get("doc_version") == version`, rebuild index), `HybridRetriever` (gọi cả hai).

- [ ] **Step 1: Test** — `test_same_chunk_id_two_versions_coexist`: index chunk `chunk_id="c1"` với `doc_version=1` và `=2` → collection có 2 điểm. `test_delete_by_doc_version_keeps_other_version`: xoá v2 → còn đúng điểm v1 (cả Qdrant in-memory và BM25). `test_hybrid_delete_by_doc_version` tương tự qua `HybridRetriever`.
- [ ] **Step 2:** chạy → FAIL.
- [ ] **Step 3:** Cài đặt như Interfaces. Nếu Qdrant cần payload index cho `metadata.doc_version` khi chạy server mode, tạo trong `_ensure_collection` (integer index).
- [ ] **Step 4:** `pytest tests/test_vector_store.py tests/test_hybrid.py tests/test_bm25.py tests/test_retrieval.py -v` → PASS.
- [ ] **Step 5: Commit** — `feat(retrieval): version-scoped point ids and delete_by_doc_version`

---

### Task 5: Schema lineage (0002) + LineageStore + FileArchive

**Files:**
- Create: `alembic/versions/0002_lineage.py`, `src/storage/lineage_store.py`, `src/storage/file_archive.py`
- Modify: `src/storage/document_registry.py` (thêm `commit_version`), `src/models.py`
- Test: `tests/test_lineage_store.py`, `tests/test_file_archive.py`, `tests/test_db_migrations.py`

**Interfaces:**
- Consumes: `db_pool`, `DocumentRegistry`.
- Produces:
  - Migration 0002 đúng spec §5.4 (`sources`, `ingestion_runs`, `messages.lineage_recorded`, `document_versions.source_id`/`ingestion_run_id`, `chunks`, `answer_retrievals`, index `answer_retrievals(chunk_row_id)`), có `downgrade`.
  - `LineageStore(pool)`:
    - `upsert_source(source_type: str, uri: str, original_name: Optional[str]) -> int`
    - `start_run(doc_name: str, source_id: Optional[int]) -> uuid.UUID` (status `running`, `started_at=now()`)
    - `finish_run(run_id: UUID, status: Literal["succeeded","failed","skipped"], error: Optional[str] = None, document_version_id: Optional[int] = None) -> None`
  - `DocumentRegistry.commit_version(*, doc_name, version, sha256, size_bytes, pages, quality, chunks: List[DocumentChunk], source_id: int, run_id: UUID) -> DocumentVersion` — một transaction: supersede active cũ, insert version (kèm `source_id`, `ingestion_run_id`), insert mọi `chunks` (`chunk_index`, `token_count` lấy từ `chunk.metadata`), cập nhật run → `succeeded` + `document_version_id`. `DocumentVersion` thêm field `id: Optional[int] = None`, `source_uri: Optional[str] = None`, `ingestion_run_id: Optional[str] = None` (chỉ thêm, không đổi field cũ; `history` điền chúng).
  - `FileArchive(root: Path)`: `path_for(sha256: str, ext: str) -> Path` (= `root/".versions"/f"{sha256}{ext}"`), `store(src: Path, sha256: str, ext: str) -> Path` (copy nếu chưa có — idempotent, ghi tạm rồi `os.replace`).

- [ ] **Step 1: Test** — `test_commit_version_writes_version_chunks_and_run(db_pool)`: sau commit, `ingestion_runs.status='succeeded'`, `document_version_id` khớp, số dòng `chunks` = số chunk. `test_commit_version_is_atomic(db_pool)`: chunk trùng `chunk_id` trong cùng version → `UniqueViolation`, và không có version/chunk nào được ghi, run vẫn `running`. `test_upsert_source_is_idempotent`. `test_archive_store_twice_same_sha` (gọi 2 lần không lỗi, 1 file). `test_migration_0002_roundtrip` (downgrade tới `0001` rồi upgrade).
- [ ] **Step 2:** chạy → FAIL.
- [ ] **Step 3:** Cài đặt.
- [ ] **Step 4:** `pytest tests/test_lineage_store.py tests/test_file_archive.py tests/test_db_migrations.py -v` → PASS.
- [ ] **Step 5: Commit** — `feat(lineage): lineage schema, lineage store and file archive`

---

### Task 6: Luồng nạp ghi lineage + cập nhật an toàn + xoá giữ archive

**Files:**
- Modify: `src/application/ingestion_service.py`, `src/api/dependencies.py`
- Test: `tests/test_ingestion_lineage.py` (mới), `tests/test_ingestion_versioning.py` (phải vẫn xanh)

**Interfaces:**
- Consumes: Task 4 (`delete_by_doc_version`), Task 5 (`LineageStore`, `commit_version`, `FileArchive`).
- Produces: `IngestionService(..., registry, lineage: Optional[LineageStore] = None, archive: Optional[FileArchive] = None, emitter: Optional[LineageEmitter] = None)` (emitter từ Task 8; Task 6 dùng `NullEmitter` nếu `None`). Hành vi theo spec §5.5:
  1. Ghi tạm + hash (như cũ). Trùng nội dung → `start_run` + `finish_run(skipped)`, trả `already_exists` như cũ.
  2. Lưu archive `FileArchive.store(...)`; `upsert_source("upload", str(archive_path), original_filename)`; `start_run`.
  3. `version = next_version`; extract/chunk từ **file archive**; gắn `content_hash`, `doc_version`; `index_chunks`.
  4. `commit_version(...)`. Lỗi ở bước 3–4 → `delete_by_doc_version(doc, version)` nếu đã index, `finish_run(failed, error=str(e))`, xoá file tạm; **không** đụng chunk/file/version cũ; ném lại lỗi như hiện tại.
  5. Sau commit: nếu có version cũ active trước đó → `delete_by_doc_version(doc, old_version)`; `os.replace(tmp, upload_dir/doc_name)` để thay file phục vụ.
  - `delete_document`: xoá chunk Qdrant/BM25 + file phục vụ + `mark_deleted`; **giữ** `.versions/` và `chunks`.
  - `list_documents` bỏ qua thư mục (đã chỉ lấy `is_file()` và bỏ tên bắt đầu `.`) — thêm test để khoá hành vi.

- [ ] **Step 1: Test** (dùng `TestClient(app)` như `test_ingestion_versioning.py`, helper `_pdf`):
  - `test_ingest_records_source_run_and_chunks`: upload `a.pdf` → 1 source `upload` với `uri` kết thúc bằng `.versions/<sha>.pdf`, file đó tồn tại, 1 run `succeeded`, số dòng `chunks` = `chunks_indexed`.
  - `test_failed_update_keeps_v1`: upload v1; monkeypatch `DocumentRegistry.commit_version` ném `RuntimeError` → upload v2 trả lỗi 5xx; sau đó chunk trong retriever đều có `doc_version == 1`, file phục vụ có sha của v1, `history` chỉ có v1 `active`, run mới nhất `failed`.
  - `test_failed_extraction_on_update_keeps_v1`: tương tự nhưng v2 là PDF hỏng.
  - `test_successful_update_removes_only_old_chunks`: v1 → v2 → mọi chunk có `doc_version == 2`; `chunks` trong Postgres còn đủ dòng của cả v1 và v2.
  - `test_duplicate_upload_records_skipped_run`.
  - `test_revert_to_old_content_creates_v3` (Review Focus 2): A → B → A ⇒ `history` versions `[1,2,3]`, v3 `active`, không lỗi.
  - `test_nfd_filename_resolves_lineage` (Review Focus 1): upload tên `unicodedata.normalize("NFD", "tài liệu.pdf")` → `history("tài liệu.pdf")` (NFC) có v1, source `original_name` đã lưu.
  - `test_delete_keeps_archive_and_chunks`: sau DELETE, file `.versions/<sha>.pdf` còn, dòng `chunks` còn, version `deleted`.
  - `test_concurrent_same_name_one_fails_cleanly` (Review Focus 5): gọi `IngestionService.ingest` song song bằng 2 thread với 2 nội dung khác nhau cùng tên → có đúng một version mới cho mỗi số version, mọi run kết thúc `succeeded`/`failed` (không còn `running`), và chunk trong retriever chỉ thuộc các version có trong `document_versions` với status `active` (sau cùng).
  - `test_list_documents_ignores_versions_dir`.
- [ ] **Step 2:** chạy → FAIL.
- [ ] **Step 3:** Cài đặt theo Interfaces. Wiring `LineageStore`, `FileArchive(Path(settings.upload_dir))` trong `get_ingestion_service`; background job (`run_ingestion_job`) dùng cùng service nên tự hưởng.
- [ ] **Step 4:** `pytest tests/test_ingestion_lineage.py tests/test_ingestion_versioning.py tests/test_file_storage.py tests/test_api.py -v` → PASS.
- [ ] **Step 5: Commit** — `feat(ingestion): record lineage and make updates failure-safe`

---

### Task 7: Ghi lineage câu trả lời

**Files:**
- Modify: `src/storage/message_queries.py`, `src/application/chat_service.py`, `src/models.py`
- Test: `tests/test_answer_lineage.py` (mới)

**Interfaces:**
- Consumes: Task 5 schema.
- Produces:
  - `src.models.AnswerRetrieval(BaseModel)`: `rank: int`, `chunk_id: str`, `doc_name: str`, `doc_version: Optional[int]`, `page_number: int`, `score: Optional[float]`, `cited: bool`.
  - `SessionStore.add_message(..., retrievals: Optional[List[AnswerRetrieval]] = None) -> str`: khi `retrievals is not None` → trong cùng transaction insert `answer_retrievals` (lookup `chunk_row_id` theo `(doc_name NFC, doc_version, chunk_id)` qua join `chunks`↔`document_versions`; không thấy → NULL) và set `lineage_recorded = true`.
  - `ChatService._build_retrievals(response: QAResponse) -> List[AnswerRetrieval]`: rank bắt đầu 1 theo thứ tự `retrieved_chunks`; `doc_version = chunk.metadata.get("doc_version")`; `cited = (doc_name, page_number) ∈ {(c.doc_name, c.page_number) for c in response.citations}`. `_persist_turn` truyền `retrievals` cho tin nhắn assistant (luôn là list, kể cả rỗng).

- [ ] **Step 1: Test** — `test_answer_records_retrievals_with_versions` (ingest thật một PDF, `ChatService` với agent giả trả `QAResponse` có `retrieved_chunks` lấy từ retriever và một `Citation`) → `answer_retrievals` đúng rank/cited, `chunk_row_id` không NULL. `test_same_chunk_id_resolves_to_used_version` (Review Focus 3): ingest v1 và v2 có chunk trùng `chunk_id`; câu trả lời dùng chunk payload v1 → `chunk_row_id` trỏ dòng của v1. `test_legacy_payload_without_version` (Review Focus 4): chunk không có `doc_version` → dòng có `doc_version` NULL, `chunk_row_id` NULL. `test_abstain_without_chunks_sets_flag`: `retrieved_chunks=[]` → 0 dòng, `lineage_recorded = true`. `test_stream_path_records_lineage`: qua `answer_stream`.
- [ ] **Step 2:** chạy → FAIL.
- [ ] **Step 3:** Cài đặt.
- [ ] **Step 4:** `pytest tests/test_answer_lineage.py tests/test_session_store.py tests/test_agentic_rag.py -v` → PASS.
- [ ] **Step 5: Commit** — `feat(lineage): record which chunks each answer used`

---

### Task 8: API lineage

**Files:**
- Create: `src/application/lineage_service.py`, `src/api/routers/lineage.py`
- Modify: `src/storage/lineage_store.py` (truy vấn đọc), `src/models.py`, `src/api/routes.py`, `src/api/dependencies.py`
- Test: `tests/test_lineage_api.py`

**Interfaces:**
- Consumes: Task 5–7.
- Produces:
  - Models: `LineageChunk` (`rank, score, cited, chunk_id, page_number, text: Optional[str], doc_name, doc_version: Optional[int], sha256: Optional[str], quality: Optional[IngestionQuality], ingested_at: Optional[str], ingestion_run_id: Optional[str], source_type: Optional[str], source_uri: Optional[str], original_name: Optional[str]`); `MessageLineage` (`message_id, session_id, created_at, answer, lineage_available: bool, chunks: List[LineageChunk]`); `VersionUsage` (`message_id, session_id, created_at, question: Optional[str], chunks_used: int, cited: bool`); `VersionUsagesResponse` (`doc_name, version, total: int, items: List[VersionUsage]`).
  - `LineageStore.message_lineage(message_id: str) -> Optional[MessageLineage]`, `LineageStore.version_usages(doc_name: str, version: int, limit: int, offset: int) -> Optional[VersionUsagesResponse]` (None nếu version không tồn tại). `question` = `standalone_question` của tin assistant, cắt 200 ký tự.
  - Routes (sau `verify_api_key`): `GET /api/v1/messages/{message_id}/lineage` (404 nếu không có hoặc role `user`), `GET /api/v1/documents/{doc_name}/versions/{version}/usages?limit=20&offset=0` (limit 1–100; 404 nếu version không tồn tại). `GET /documents/{doc_name}/versions` trả thêm `source_uri`, `ingestion_run_id`.
- [ ] **Step 1: Test** — `test_message_lineage_full_chain`, `test_lineage_survives_update_and_delete` (sau v2 và sau DELETE, lineage câu trả lời cũ vẫn có `text`, `doc_version == 1`, `source_uri` trỏ file `.versions/` tồn tại), `test_usages_lists_messages_for_version` (v1 dùng bởi 2 câu trả lời → `total == 2`; v2 → 0), `test_lineage_404_for_user_message`, `test_usages_404_unknown_version`, `test_old_message_lineage_unavailable` (insert message trực tiếp với `lineage_recorded=false` → `lineage_available is False`, `chunks == []`), `test_versions_endpoint_backward_compatible` (các key cũ vẫn có).
- [ ] **Step 2:** chạy → FAIL.
- [ ] **Step 3:** Cài đặt (router mỏng → `LineageService` → `LineageStore`; lỗi miền dùng `NotFoundError`).
- [ ] **Step 4:** `pytest tests/test_lineage_api.py -v` → PASS.
- [ ] **Step 5: Commit** — `feat(api): lineage and version-usage endpoints`

---

### Task 9: OpenLineage emitter + Marquez

**Files:**
- Create: `src/lineage/__init__.py`, `src/lineage/openlineage_emitter.py`
- Modify: `pyproject.toml` (`openlineage-python>=1.20`), `docker-compose.yml` (profile `lineage`), `src/application/ingestion_service.py`, `src/api/dependencies.py`
- Test: `tests/test_openlineage_emitter.py`

**Interfaces:**
- Produces:
  - `LineageEmitter` (Protocol): `run_started(run_id: UUID, doc_name: str, source_uri: str) -> None`, `run_completed(run_id, doc_name, source_uri, version: DocumentVersion) -> None`, `run_failed(run_id, doc_name, source_uri, error: str) -> None`.
  - `NullEmitter` (no-op), `OpenLineageEmitter(url: str, namespace: str, qdrant_namespace: str, collection: str, transport=None)` (`transport` để test chèn transport ghi vào list).
  - `build_emitter(settings) -> LineageEmitter`: `NullEmitter` khi `openlineage_url` rỗng.
  - Sự kiện theo spec §5.7: job `ingest_document`, `runId = run_id`, input `namespace="file://<hostname>"` `name=source_uri`, output `namespace=f"qdrant://{host hoặc 'embedded'}"` `name=collection` với facet `dataQualityMetrics` (`rowCount = chunks`) và facet tuỳ biến `ragIngestionQuality` (các trường `IngestionQuality` + `doc_version`, `sha256`). Mọi lời gọi bọc `try/except Exception` → `logger.warning`.
  - Compose: `marquez` (`marquezproject/marquez`, cổng `5000:5000`, `5001:5001`, trỏ DB `marquez` trên service `postgres`) và `marquez-web` (`marquezproject/marquez-web`, `3000:3000`), `profiles: ["lineage"]`. Xác minh phiên bản image tương thích Postgres 16; nếu không, ghi lại lựa chọn trong README.
- [ ] **Step 1: Test** — `test_emits_start_and_complete_with_quality_facet` (transport giả; kiểm `eventType`, `run.runId`, tên job, input/output namespace+name, facet `dataQualityMetrics.rowCount`), `test_emits_fail_on_error`, `test_transport_error_does_not_break_ingest` (transport ném lỗi → upload vẫn 200), `test_null_emitter_when_url_empty`.
- [ ] **Step 2:** chạy → FAIL.
- [ ] **Step 3:** Cài đặt; `IngestionService` gọi emitter ở `start_run`/`commit`/`failed`.
- [ ] **Step 4:** `pytest tests/test_openlineage_emitter.py tests/test_ingestion_lineage.py -v` → PASS. Kiểm tra tay: `docker compose --profile lineage up -d postgres marquez marquez-web`, chạy API với `OPENLINEAGE_URL=http://localhost:5000`, upload một PDF, mở `http://localhost:3000` thấy job `ingest_document` với input file và output Qdrant. Chụp ảnh → `docs/images/marquez-lineage.png`.
- [ ] **Step 5: Commit** — `feat(lineage): emit openlineage events to marquez`

---

### Task 10: Script chuyển dữ liệu SQLite → Postgres + nạp lại

**Files:**
- Create: `scripts/migrate_sqlite_to_postgres.py`
- Test: `tests/test_migrate_script.py`

**Interfaces:**
- Consumes: `run_migrations`, `IngestionService` (cho `--reingest`).
- Produces: CLI `python scripts/migrate_sqlite_to_postgres.py [--sessions data/chat_history.db] [--registry data/document_registry.db] [--reingest] [--yes] [--dry-run]`; hàm `migrate_sessions(sqlite_path: Path, pool) -> Dict[str, int]`, `migrate_registry(sqlite_path: Path, pool) -> Dict[str, int]`, `reingest_uploads(service: IngestionService, upload_dir: Path) -> Dict[str, int]` (đếm `reingested`/`skipped`/`failed`).
  - Copy theo spec §5.8, `ON CONFLICT DO NOTHING`; thời gian chuỗi SQLite → `timestamptz` UTC; file SQLite không tồn tại → bỏ qua bảng đó và in ra.
  - `--reingest`: in host + collection Qdrant, hỏi `y/N` trừ khi `--yes`; với mỗi file trong `upload_dir` (bỏ `.versions`): bỏ qua nếu đã có version `active`; nếu không → `retriever.delete_by_doc_name(doc)` rồi `service.ingest(doc, open(file))`. Lỗi một file không dừng các file khác.
  - Cuối cùng in bảng số dòng nguồn/đích mỗi bảng.
- [ ] **Step 1: Test** — tạo SQLite mẫu bằng schema cũ (copy chuỗi `SCHEMA_SQL` cũ vào test làm fixture) với 2 session, 3 message (có `citations_json`), 2 version → chạy `migrate_sessions` + `migrate_registry` 2 lần → số dòng không đổi lần 2, `citations` là list, thời gian đúng. `test_reingest_skips_active_docs`: dùng `IngestionService` thật với retriever in-memory, 2 file → lần 1 `reingested == 2`, lần 2 `skipped == 2`.
- [ ] **Step 2:** chạy → FAIL.
- [ ] **Step 3:** Cài đặt.
- [ ] **Step 4:** `pytest tests/test_migrate_script.py -v` → PASS. `python scripts/migrate_sqlite_to_postgres.py --dry-run` trên dữ liệu thật in ra số dòng sẽ copy.
- [ ] **Step 5: Commit** — `feat(scripts): sqlite to postgres migration with optional re-ingest`
- [ ] **Step 6: Hỏi người dùng** trước khi chạy `--reingest` thật (ghi vào Qdrant Cloud collection `technical_documents_e5`). Chỉ chạy khi được đồng ý.

---

### Task 11: Tài liệu & kiểm tra cuối

**Files:**
- Modify: `README.md`, `.env.example`, `docs/TECHNICAL_DOCUMENTATION.md` (mục storage nếu có)

- [ ] **Step 1:** README: kiến trúc (Postgres + sơ đồ lineage `answer → chunk → version → source`), quickstart (`docker compose up -d postgres`, `alembic upgrade head`, script chuyển dữ liệu), mục API lineage với ví dụ `curl` cho 2 endpoint mới, mục OpenLineage/Marquez (`--profile lineage`, `OPENLINEAGE_URL`) kèm ảnh, cây `src/` thêm `lineage/`.
- [ ] **Step 2:** `ruff check src tests scripts` → sạch; `pytest -q` → toàn bộ PASS.
- [ ] **Step 3:** `python scripts/compare_models.py --no-judge --configs '[{"name":"after","embedding":"intfloat/multilingual-e5-large-instruct","reranker":"BAAI/bge-reranker-v2-m3"}]'` → rerank Recall@1/3/5 bằng lần chạy trước khi bắt đầu (cùng cấu hình reranker hiện hành).
- [ ] **Step 4:** `docker compose up --build` → `migrate` thoát 0, `api` healthy, upload + hỏi qua UI, `GET /messages/{id}/lineage` trả chuỗi đầy đủ.
- [ ] **Step 5: Commit** — `docs: postgres storage and data lineage`

# Thiết kế: Chuyển storage sang PostgreSQL & Data Lineage (OpenLineage + Marquez)

- **Ngày**: 2026-12-16
- **Trạng thái**: Chờ duyệt (đã qua builder check, câu hỏi mở đã được người dùng trả lời)
- **Phạm vi**: Mảng 1/4 của đợt nâng cấp "AI Data Engineer" (thứ tự: lineage → nạp đa nguồn → theo dõi pipeline → MCP server)

---

## 1. Mục đích & bối cảnh

Dự án là portfolio ứng tuyển vị trí **AI Data Engineer**. Người dùng đã có dự án DE thuần (Airflow, dbt, ETL), nên dự án RAG này phải chứng minh **nửa "AI" của JD**: biến tài liệu thô thành dữ liệu sẵn sàng cho RAG và chứng minh dữ liệu đó **truy vết được và đáng tin**.

Các câu JD mảng này nhắm tới:
- *"Xây dựng và duy trì Data Lineage, đảm bảo có thể truy vết dữ liệu từ Source System đến AI Application."*
- *"Document Versioning"*, *"Schema Evolution"*, *"PostgreSQL"*.
- Ưu tiên: *"OpenLineage hoặc các giải pháp Data Lineage"*.

**Hiện trạng:**
- `chunk.metadata` trong Qdrant đã có `content_hash` và `doc_version` (commit `f88e5b5`).
- `Citation` chỉ có `doc_name` + `page_number`; tin nhắn lưu `citations_json` dạng đó. Không biết câu trả lời dựa trên **phiên bản nào, chunk nào** → chuỗi truy vết đứt ở bước câu trả lời. Khi tài liệu cập nhật, chunk cũ bị xoá khỏi Qdrant nên cũng không xem lại được nội dung đã dùng.
- Storage dùng SQLite ở 2 chỗ: `src/storage/session_store.py` (+ `session_queries.py`, `message_queries.py`, `schema.py`) và `src/storage/document_registry.py`.

## 2. Mục tiêu / Không làm / Thất bại nếu

**Mục tiêu**
1. Thay SQLite bằng **PostgreSQL** (chạy Docker qua OrbStack), schema quản lý bằng **Alembic migration**.
2. Truy vết **xuôi**: từ một câu trả lời → các chunk đã dùng (thứ hạng, điểm, có được trích dẫn không, nội dung) → phiên bản tài liệu (sha256, thời điểm nạp, chỉ số chất lượng) → nguồn gốc (upload, tên file gốc, đường dẫn lưu).
3. Truy vết **ngược**: một phiên bản tài liệu đã được dùng trong những câu trả lời nào (phân tích ảnh hưởng khi tài liệu sai).
4. Phát sự kiện **OpenLineage** cho mỗi lần nạp tài liệu; xem đồ thị trong **Marquez**. Bật/tắt bằng biến môi trường.
5. Chuyển dữ liệu SQLite hiện có sang Postgres bằng một script chạy lại được.

**Không làm (để cho các mảng sau hoặc bỏ)**
- Nạp từ web/MinIO, incremental scheduler (mảng 2). Mảng này chỉ chuẩn bị bảng `sources` để mảng 2 cắm vào.
- Dashboard theo dõi pipeline (mảng 3). Bảng `ingestion_runs` ở đây là nền cho mảng 3 nhưng không làm dashboard.
- MCP server (mảng 4).
- UI lineage trong React frontend — chỉ làm API + Marquez UI.
- Chuyển Qdrant sang server mode / chạy nhiều worker API.
- Giữ song song backend SQLite.

**Thất bại nếu (dù chạy được)**
- Mất session/tin nhắn/version cũ khi chuyển sang Postgres.
- Cập nhật tài liệu bị lỗi giữa chừng làm mất phiên bản đang chạy (chunk hoặc file).
- Thay đổi hình dạng response API hiện có (frontend đang dùng) — kể cả định dạng thời gian (`2026-12-16T10:31:00Z`).
- Lỗi ghi lineage hoặc lỗi gửi OpenLineage làm hỏng câu trả lời hoặc làm hỏng việc nạp tài liệu.
- Recall@K / hành vi RAG thay đổi (mảng này không đụng retrieval).

## 3. Ràng buộc

- Python 3.12 (local) / 3.11 (CI), FastAPI sync, chạy một worker.
- Local: OrbStack (Docker 29.x), `docker compose`.
- Test chạy trên **Postgres thật** (không mock DB): local qua `docker compose up -d postgres`, CI qua GitHub Actions service container.
- Dự án dùng SQL thuần, không ORM — giữ phong cách đó.

## 4. Các phương án đã cân nhắc

| | Mô tả | Đánh đổi |
|---|---|---|
| **A** | Lineage tự xây trong DB + API truy vết | Gọn, đủ để truy vết thật; không có từ khoá OpenLineage, không có đồ thị |
| **B (đã chọn)** | A + phát sự kiện OpenLineage sang Marquez (tùy chọn) | Đúng mục ưu tiên JD, có ảnh đồ thị cho README; compose nặng hơn. Lineage tới từng câu trả lời vẫn nằm ở A |
| Storage: SQLite giữ nguyên | | Không chứng minh PostgreSQL/schema evolution; Marquez vẫn cần Postgres |
| **Storage: Postgres thay hẳn SQLite (đã chọn)** | psycopg 3 + SQL thuần + Alembic | Local luôn cần Postgres (một lệnh compose) |
| Storage: hỗ trợ cả hai | | Gấp đôi code/test, không thêm điểm |

Người dùng chọn **B** và **Postgres thay hẳn SQLite**.

## 5. Thiết kế

### 5.1 Hạ tầng

`docker-compose.yml` thêm:
- `postgres` (image `postgres:16`), volume riêng, healthcheck `pg_isready`. Script init tạo 2 database: `rag` (ứng dụng) và `marquez`.
- `migrate`: one-shot chạy `alembic upgrade head` rồi thoát; `api` `depends_on` `migrate` (`service_completed_successfully`) và `postgres` (`service_healthy`).
- `marquez` (API, cổng 5000/5001) + `marquez-web` (UI, cổng 3000), đặt trong compose **profile `lineage`** để mặc định không chạy (`docker compose --profile lineage up`).

Builder cần xác minh phiên bản Postgres mà image Marquez hiện tại hỗ trợ; nếu không tương thích với 16 thì hạ xuống bản Marquez hỗ trợ.

### 5.2 Cấu hình (`src/config.py`)

- Thêm `database_url: str = "postgresql://rag:rag@localhost:5432/rag"`.
- **Bỏ** `session_db_path`, `document_registry_path`.
- Thêm `openlineage_url: str = ""` (rỗng = tắt), `openlineage_namespace: str = "agentic-rag"`.
- `.env.example`, README cập nhật tương ứng.

### 5.3 Kết nối DB

Module mới `src/storage/db.py`: một `psycopg_pool.ConnectionPool` dùng chung (tạo trong lifespan FastAPI, đóng khi tắt), helper `transaction()` context manager. `SessionStore` và `DocumentRegistry` nhận pool thay vì đường dẫn file. Giữ nguyên **interface công khai** của hai lớp này (tên method, kiểu trả về) để `ChatService`, `IngestionService`, router không phải đổi logic.

### 5.4 Schema (Alembic)

`alembic/` ở gốc repo, `alembic.ini`, migration viết bằng SQL thuần (`op.execute`). Migration đầu `0001_initial` tạo các bảng tương đương SQLite; migration `0002_lineage` thêm bảng lineage — tách hai bước để README minh họa được schema evolution.

**0001_initial** (tương đương hiện tại, đổi kiểu cho đúng):
```sql
sessions (id TEXT PK, title TEXT NOT NULL, created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now())
messages (id TEXT PK, session_id TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE,
          role TEXT NOT NULL CHECK (role IN ('user','assistant')), content TEXT NOT NULL,
          standalone_question TEXT, citations JSONB, reasoning_steps JSONB,
          created_at TIMESTAMPTZ DEFAULT now())
document_versions (id BIGSERIAL PK, doc_name TEXT NOT NULL, version INT NOT NULL, sha256 TEXT NOT NULL,
          size_bytes BIGINT NOT NULL, status TEXT NOT NULL CHECK (status IN ('active','superseded','deleted')),
          pages INT NOT NULL, chunks INT NOT NULL, quality JSONB NOT NULL,
          created_at TIMESTAMPTZ DEFAULT now(), UNIQUE (doc_name, version))
-- + các index hiện có
```
Ra API, mỗi endpoint **giữ đúng định dạng thời gian nó đang trả** (quyết định của Claude): session/message dạng `YYYY-MM-DDTHH:MM:SSZ`; `document_versions.created_at` dạng `datetime.isoformat()` (micro giây, `+00:00`) như hiện tại. Endpoint mới dùng `isoformat()` UTC. `citations`/`reasoning_steps` trả ra list như cũ.

**0002_lineage:**
```sql
sources (id BIGSERIAL PK, source_type TEXT NOT NULL,      -- 'upload' (mảng 2 thêm 'web', 'minio')
         uri TEXT NOT NULL,                                 -- upload: đường dẫn file đã lưu
         original_name TEXT, created_at TIMESTAMPTZ DEFAULT now(),
         UNIQUE (source_type, uri))

ingestion_runs (id UUID PK,                                 -- cũng là runId của OpenLineage
         source_id BIGINT REFERENCES sources, doc_name TEXT NOT NULL,
         status TEXT NOT NULL CHECK (status IN ('running','succeeded','failed','skipped')),
         started_at TIMESTAMPTZ NOT NULL, finished_at TIMESTAMPTZ, error TEXT,
         document_version_id BIGINT REFERENCES document_versions)   -- NULL nếu failed/skipped

-- Phân biệt "chưa ghi lineage" (tin nhắn cũ) với "đã ghi, 0 chunk" (abstain không có ngữ cảnh)
ALTER TABLE messages ADD COLUMN lineage_recorded BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE document_versions ADD COLUMN source_id BIGINT REFERENCES sources;
ALTER TABLE document_versions ADD COLUMN ingestion_run_id UUID REFERENCES ingestion_runs;

chunks (id BIGSERIAL PK, document_version_id BIGINT NOT NULL REFERENCES document_versions,
        chunk_id TEXT NOT NULL, page_number INT NOT NULL, chunk_index INT NOT NULL,
        text TEXT NOT NULL, token_count INT,
        UNIQUE (document_version_id, chunk_id))

answer_retrievals (message_id TEXT NOT NULL REFERENCES messages ON DELETE CASCADE,
        rank INT NOT NULL, chunk_row_id BIGINT REFERENCES chunks,   -- NULL nếu không khớp (dữ liệu cũ)
        chunk_id TEXT NOT NULL, doc_name TEXT NOT NULL, doc_version INT, page_number INT NOT NULL,
        score DOUBLE PRECISION, cited BOOLEAN NOT NULL,
        PRIMARY KEY (message_id, rank))
CREATE INDEX ON answer_retrievals (chunk_row_id);
```

Ghi chú thiết kế:
- **`chunk_id` không duy nhất giữa các phiên bản** (băm từ `doc_name`, trang, thứ tự, 30 ký tự đầu — `src/ingestion/chunker.py`), nên khoá chunk là `(document_version_id, chunk_id)`.
- **ID điểm Qdrant phải gắn phiên bản** (`uuid5(f"{chunk_id}:v{doc_version}")`). ID hiện tại là `uuid5(chunk_id)`, nên chunk trùng giữa v1 và v2 sẽ ghi đè nhau và việc dọn chunk v2 khi cập nhật lỗi sẽ xoá mất chunk v1. Chunk không có `doc_version` giữ ID cũ. Retriever thêm `delete_by_doc_version(doc_name, version)`. (Phát hiện khi lập kế hoạch.)
- **Postgres giữ bản ghi gốc của chunk (kể cả text); Qdrant là chỉ mục phục vụ suy ra từ đó.** Khi tài liệu lên v2, chunk v1 bị xoá khỏi Qdrant nhưng vẫn còn trong Postgres → câu trả lời cũ vẫn xem lại được đúng đoạn văn đã dùng. (Quyết định của Claude; corpus nhỏ nên chi phí lưu text không đáng kể.)
- `answer_retrievals` **sao chép** `doc_name`, `doc_version`, `page_number` từ payload chunk lúc trả lời, nên vẫn đọc được dù không join được `chunks` (chunk nạp trước khi có mảng này).

### 5.5 Ghi lineage

**Khi nạp** (`IngestionService._process_stored_file` / `_store_upload`):
1. Upsert `sources` (`source_type='upload'`, `uri` = đường dẫn file đã lưu, `original_name`).
2. Tạo `ingestion_runs` trạng thái `running` (UUID mới).
3. Extract → chunk → index Qdrant như hiện tại.
4. Trong **một transaction**: insert `document_versions` (kèm `source_id`, `ingestion_run_id`), insert toàn bộ `chunks`, cập nhật run → `succeeded` + `document_version_id`, đánh dấu version cũ `superseded`.
5. Nếu lỗi: run → `failed` + `error`; giữ nguyên hành vi dọn dẹp hiện có (xoá file chưa index). Trường hợp `already_exists`: run → `skipped`.
6. Thứ tự Qdrant trước / Postgres sau giữ như hiện tại. Nếu bước 4 lỗi sau khi Qdrant đã index, xoá chunk vừa index khỏi Qdrant (bù trừ) rồi đánh dấu run `failed`.

**Cập nhật an toàn khi lỗi** (người dùng chọn sửa trong mảng này). Hiện tại `_store_upload` xoá chunk cũ khỏi Qdrant và ghi đè file gốc *trước* khi xử lý bản mới; nếu xử lý lỗi, `_process_stored_file` xoá file → tài liệu mất cả chunk lẫn file, còn lineage trỏ về file đã bị ghi đè. Luồng mới:
- **Lưu trữ file theo nội dung**: mỗi phiên bản có một bản sao bất biến `data/uploads/.versions/<sha256><ext>`; `sources.uri` (và `document_versions`) trỏ vào bản này. File ở `data/uploads/<doc_name>` vẫn là bản phục vụ cho UI (đường dẫn, `list_documents`, `find_document_path`, API xem tài liệu không đổi). `list_documents` bỏ qua thư mục `.versions`.
- **Thứ tự cập nhật**: ghi file mới vào `.versions/` → extract/chunk → index chunk mới vào Qdrant (cùng `doc_name`, khác `doc_version`) → commit Postgres → **sau đó** mới xoá chunk của phiên bản cũ khỏi Qdrant và thay file phục vụ bằng bản mới (ghi file tạm rồi `os.replace`).
- **Khi lỗi** ở bất kỳ bước nào trước commit: xoá chunk mới (nếu đã index), giữ nguyên chunk cũ, file phục vụ cũ và version cũ `active`; run `failed`. Không xoá file trong `.versions/` của phiên bản cũ.
- Trong khoảng ngắn giữa index chunk mới và xoá chunk cũ, retrieval có thể thấy cả hai phiên bản — chấp nhận được. Builder có thể lọc theo version `active` nếu rẻ.
- **Xoá tài liệu**: xoá chunk khỏi Qdrant và file phục vụ, version → `deleted`; **giữ** file trong `.versions/` và các dòng `chunks` để lineage câu trả lời cũ vẫn xem được.

**Khi trả lời** (`ChatService._persist_turn`, dùng chung cho `answer` và `answer_stream`): trong **cùng transaction** với việc insert tin nhắn assistant, insert một dòng `answer_retrievals` cho mỗi `response.retrieved_chunks` (thứ tự = `rank`, `score`, `cited` = có `Citation` cùng `doc_name` + `page_number`). `chunk_row_id` lấy bằng lookup `(doc_name, doc_version, chunk_id)` → `chunks.id`; không thấy thì NULL. Câu trả lời abstain không có chunk thì không có dòng nào. Mọi tin nhắn assistant mới ghi `lineage_recorded = true`; API lineage trả `lineage_available = lineage_recorded` (quyết định của Claude).

### 5.6 API mới

- `GET /api/v1/messages/{message_id}/lineage` → câu trả lời, danh sách chunk đã dùng (rank, score, cited, page, text, version, sha256, quality, thời điểm nạp, run id, nguồn). 404 nếu không có message hoặc message là của user.
- `GET /api/v1/documents/{doc_name}/versions/{version}/usages?limit=&offset=` → các câu trả lời đã dùng phiên bản này (message_id, session_id, thời điểm, số chunk dùng, có được trích dẫn không, đoạn đầu câu hỏi).
- `GET /api/v1/documents/{doc_name}/versions` giữ nguyên, bổ sung thêm `source` và `ingestion_run_id` (chỉ thêm trường, không đổi trường cũ).

Router đặt trong `src/api/routers/` theo khuôn hiện có (router mỏng → service ở `src/application/` → truy vấn ở `src/storage/`). Model response trong `src/models.py`.

### 5.7 OpenLineage

Module `src/lineage/openlineage_emitter.py`, dùng thư viện `openlineage-python`:
- Tắt khi `openlineage_url` rỗng (emitter no-op).
- Mỗi `ingestion_run` phát `START` rồi `COMPLETE` hoặc `FAIL`, `runId` = id của `ingestion_runs`.
- Job: namespace = `openlineage_namespace`, name = `ingest_document`.
- Input dataset: `namespace = "file://<host>"` (mảng 2 sẽ thêm `s3://`, `https://`), `name` = `uri` của source.
- Output dataset: `namespace = "qdrant://<url hoặc 'embedded'>"`, `name` = tên collection; facet `dataQualityMetrics` (rowCount = số chunk) + facet tùy biến chứa chỉ số chất lượng (`empty_page_ratio`, `ocr_ratio`, `duplicate_chunk_ratio`…) và `doc_version`, `sha256`.
- Gửi trong luồng nền / bắt mọi exception, log warning — **không bao giờ** làm hỏng việc nạp.

Kết quả mong đợi: Marquez UI hiển thị đồ thị `file:// … → ingest_document → qdrant://…/technical_documents`, với lịch sử run và facet chất lượng. Chụp ảnh đưa vào README.

### 5.8 Chuyển dữ liệu cũ

`scripts/migrate_sqlite_to_postgres.py --sessions data/chat_history.db --registry data/document_registry.db [--dry-run]`:
- Copy sessions, messages (`citations_json` → `citations` JSONB…), document_versions. Chuyển chuỗi thời gian sang `TIMESTAMPTZ`.
- Idempotent: `ON CONFLICT DO NOTHING`, chạy lại không nhân bản.
- **Nạp lại toàn bộ corpus** (người dùng chọn). Thực tế hiện tại: 4 tài liệu trong `data/uploads` được nạp vào Qdrant Cloud (collection `technical_documents_e5`) *trước* khi có registry, chunk không có `doc_version`/`content_hash`, và `data/document_registry.db` không tồn tại. Backfill từ Qdrant vì thế không có gì để dựa vào và không tính được chỉ số chất lượng. Script có cờ `--reingest`: với mỗi file trong `data/uploads`, xoá chunk hiện có của tài liệu trong Qdrant rồi chạy lại pipeline nạp qua `IngestionService` → mỗi tài liệu thành v1 với `sources`, `ingestion_runs`, `chunks`, chỉ số chất lượng và file `.versions/` đầy đủ (và phát sự kiện OpenLineage nếu bật).
- `--reingest` hỏi xác nhận (hoặc `--yes`) vì nó ghi vào collection đang chạy thật; in tên collection + host trước khi chạy. Tài liệu đã có version `active` trong Postgres (do lần chạy trước) thì bỏ qua → chạy lại an toàn.
- Nếu SQLite registry có dữ liệu (máy khác), copy như mô tả ở trên; tài liệu đã có version được copy thì `--reingest` vẫn bỏ qua.
- Tin nhắn cũ **không** có `answer_retrievals` (không có dữ liệu để dựng lại) — API lineage trả danh sách rỗng kèm cờ `lineage_available: false`.
- In báo cáo số dòng nguồn/đích mỗi bảng. Không xoá file SQLite.

### 5.9 Kiểm thử

- `tests/conftest.py`: fixture session-scope tạo database test riêng (`rag_test`) trên Postgres từ `TEST_DATABASE_URL` (mặc định `postgresql://rag:rag@localhost:5432/rag_test`), chạy `alembic upgrade head`; fixture function-scope `TRUNCATE` các bảng giữa các test. Thay fixture `_isolated_document_registry` và biến `SESSION_DB_PATH` hiện có. Không có Postgres → báo lỗi rõ ràng kèm lệnh khởi động.
- Test migration: `upgrade head` → `downgrade base` → `upgrade head` chạy sạch.
- Test lineage: nạp tài liệu → hỏi (agent giả lập trả về `retrieved_chunks` cố định) → `/messages/{id}/lineage` trả đủ chuỗi; cập nhật tài liệu lên v2 → lineage câu trả lời cũ vẫn trỏ v1 và vẫn có text; `/versions/1/usages` liệt kê đúng message.
- Test cập nhật lỗi: v1 đang active, cập nhật v2 mà extract/index/commit lỗi → chunk v1 vẫn trong Qdrant, file phục vụ vẫn là v1, v1 vẫn `active`, không còn chunk v2.
- Test xoá: sau khi xoá tài liệu, lineage câu trả lời cũ vẫn trả text chunk và đường dẫn `.versions/`.
- Test lỗi: emitter OpenLineage ném exception → nạp vẫn thành công; lỗi ghi Postgres sau khi index Qdrant → chunk bị dọn khỏi Qdrant, run `failed`.
- Test script chuyển dữ liệu trên một SQLite mẫu, chạy hai lần → số dòng không đổi.
- `test_session_store.py`, `test_session_api.py`, `test_ingestion_versioning.py` hiện có phải xanh mà chỉ đổi fixture.
- CI (`.github/workflows/ci.yml`): thêm `services: postgres:16`, biến `TEST_DATABASE_URL`.
- Chạy lại `scripts/compare_models.py --no-judge` để xác nhận Recall@K không đổi.

### 5.10 Tài liệu

README: mục kiến trúc (Postgres, sơ đồ lineage), mục chạy (`docker compose up -d postgres`, `alembic upgrade head`, profile `lineage`), mục API lineage với ví dụ curl, ảnh chụp Marquez. Cập nhật cây thư mục `src/`.

## 6. Phần để builder tự quyết

- Cấu trúc module chi tiết bên trong `src/storage/` (tách file theo bảng hay không).
- Kích thước pool, timeout kết nối.
- Tên chính xác các facet tùy biến OpenLineage (theo đúng quy ước `_producer`/`_schemaURL`).
- Cách đọc chunk từ Qdrant khi backfill (API scroll của client đang dùng).

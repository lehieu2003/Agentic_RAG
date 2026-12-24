# Document Q&A Assistant — Chatbot Hỏi Đáp Tài Liệu Kỹ Thuật (Agentic RAG)

Hệ thống Chatbot hỏi đáp tài liệu kỹ thuật chuyên nghiệp ứng dụng kiến trúc **Agentic RAG (Adaptive & Corrective RAG)**, xử lý tài liệu đa định dạng (PDF cả văn bản số và tài liệu scan qua OCR, DOCX, TXT, PNG, JPG, JPEG), hỗ trợ tải lên hàng loạt (batch upload), lưu trữ file gốc bền vững (`data/uploads/`) với cơ chế khử trùng lặp (deduplication), phục vụ tài liệu an toàn trong trình duyệt (safe in-browser file serving), chunking bảo toàn metadata số trang, tìm kiếm tương đồng vector với Qdrant, vòng lặp Agentic RAG với mở rộng truy vấn (query expansion), tự phản chiếu (self-reflection / corrective re-querying), trích dẫn tương tác một chạm mở đúng số trang (`#page={page}`) và cơ chế từ chối (Abstention) chống hallucination triệt để, benchmark định lượng Recall@K, tuỳ chọn tách tầng Retrieval ra server gRPC riêng, và **MCP server** để AI agent như Claude Code tìm kiếm, hỏi đáp có trích dẫn và truy vết lineage trên kho tài liệu.

---

## 1. Kiến trúc hệ thống (Architecture)

> **Xem sơ đồ kiến trúc chi tiết:** https://lehieu2003.github.io/Agentic_RAG/architecture.html (service Docker, luồng hỏi đáp LangGraph, luồng nạp tài liệu, worker, lineage, MCP). Mã nguồn trang: [docs/architecture.html](docs/architecture.html).

Hệ thống là một **modular monolith**: một codebase, một Docker image và một database PostgreSQL dùng chung, chạy thành vài process (`api`, `worker`, `mcp`). Đây không phải kiến trúc microservices. Ở quy mô này, dùng chung database giúp mỗi job ghi kết quả và lineage trong cùng một nơi, và không phải vận hành nhiều hệ thống. Riêng tầng Retrieval có thể tách ra chạy độc lập qua gRPC (mục 4). Code theo kiến trúc Clean / Hexagonal kết hợp quy trình **Agentic RAG Loop**. Backend được phân tầng với nguyên tắc dependency chỉ chảy từ ngoài vào trong (API → Application → Domain):

```
src/
├── domain/         # Lỗi nghiệp vụ (DomainError) — không phụ thuộc framework
├── application/    # Use-case services: ChatService · IngestionService · SessionService · SearchService
├── api/            # FastAPI routers mỏng + Depends providers + error handlers
├── rag/            # LangGraph Agentic RAG engine (9 node), citation guardrails
├── retrieval/      # BaseRetriever port: Hybrid (RRF) · BM25 · Cross-Encoder · gRPC
├── vector_store/   # EmbeddingModel (E5) · Qdrant
├── ingestion/      # Extract (PyMuPDF/OCR/DOCX/TXT) · semantic chunker
├── storage/        # PostgreSQL: SessionStore · DocumentRegistry · LineageStore · FileArchive
├── lineage/        # OpenLineage emitter (Marquez)
├── mcp_server/     # MCP server cho Claude Code: tool gọi API qua HTTP, không nạp model
└── eval/           # Benchmark Recall@K · synthetic QA + LLM judge
alembic/            # Migration schema PostgreSQL (0001 initial → 0002 lineage)
```

### Sơ đồ tổng thể hệ thống (System Overview)

```
                      +-----------------------------+        +-----------------------------+
                      |        Client / User        |        |   AI agent (Claude Code)    |
                      |    (React SPA / REST API)   |        +--------------+--------------+
                      +--------------+--------------+                       | MCP (streamable HTTP)
                                     | HTTP REST                            v
                                     |                       +-----------------------------+
                                     |                       | MCP server (:8765, loopback)|
                                     |                       +--------------+--------------+
                                     |                                      | HTTP REST (/search, /query, ...)
                                     v                                      |
                      +-----------------------------+                       |
                      |       FastAPI Gateway       |<----------------------+
                      | - POST   /api/v1/upload     |
                      | - GET    /api/v1/files      |
                      | - GET    /api/v1/files/{n}  |
                      | - POST   /api/v1/query      |
                      | - POST   /api/v1/search     |
                      | - GET    /api/v1/sessions   |
                      | - GET    /api/v1/sessions/id|
                      | - DELETE /api/v1/sessions/id|
                      +-------+--------------+------+
                              |              |
      +-----------------------+              +-----------------------+
      | (Upload / Ingestion)                                         | (Query / Agentic RAG)
      v                                                              v
+-----------------------------+                        +-----------------------------+
| Persistent Raw File Storage |                        |      Agentic RAG Engine     |
|   - Directory data/uploads/ |                        |   (Query Expansion, CRAG,   |
|   - Filename Deduplication  |                        |    Citation Grounding)      |
+-------------+---------------+                        +--------------+--------------+
              | (If new file)                                         |
              v                                                       v
+-----------------------------+                        +-----------------------------+
|    Ingestion Pipeline       |                        |   BaseRetriever Interface   |
|  - Unified DocumentExtractor|                        +--------------+--------------+
|  - PyMuPDF / RapidOCR (PDF) |                                       |
|  - python-docx / txt / img  |                        +--------------+--------------+
|  - Semantic Chunker         |                        |                             |
+-------------+---------------+                        v (Mode: local)               v (Mode: grpc)
              |                                 +--------------+              +---------------+
              | Upsert vectors                  | LocalRetriever|             | GrpcRetriever |
              v                                 +-------+------+              +-------+-------+
+-----------------------------+                         |                             | gRPC Channel
|   Qdrant Vector Database    |<------------------------+                             v
|  (Embedded / Port 6333)     |                                       +-------------------------------+
+-----------------------------+                                       | gRPC Retrieval Server (:50051)|
                                                                      +-------------------------------+
```

### Vòng lặp Agentic RAG (Corrective RAG & Self-Reflection Loop)

```
                            [ Câu hỏi người dùng ]
                                      |
                                      v
                         +--------------------------+
                         |     Query Expansion      |
                         | (Sinh N biến thể query)  |
                         +------------+-------------+
                                      |
                                      v
                         +--------------------------+
                         |  Multi-Query Retrieval   |
                         |  & Evidence Deduplication|
                         +------------+-------------+
                                      |
                                      v
                         +--------------------------+
                         |     Self-Reflection      |
                         |   (Đánh giá Relevance)   |
                         +------------+-------------+
                                      |
            +-------------------------+-------------------------+
            | Score < Relevance Threshold (Chưa đủ tin cậy)      | Score >= Threshold (Đủ liên quan)
            v                                                   v
+--------------------------+                         +--------------------------+
|      Query Rewrite       |                         |    Answer Generation     |
| (Viết lại truy vấn mới)  |                         |  (Dựa trên Ground Truth) |
+------------+-------------+                         +------------+-------------+
             | (Tối đa max_query_iterations)                      |
             +--------------------> Quay lại Retrieval            v
                                                     +--------------------------+
                                                     |    Citation Grounding    |
                                                     |  (Hậu kiểm & khử ảo giác)|
                                                     +------------+-------------+
                                                                  |
                                                                  v
                                                     [ Phản hồi & Trích dẫn Clickable ]
                                                     ([Tài liệu, Trang X] -> #page={page})
```

---

## 2. Các chức năng chính (Core Features)

1. **Agentic RAG Architecture (Adaptive & Corrective RAG Loop)**:
   - **Query Expansion**: Mở rộng câu hỏi đầu vào thành nhiều góc nhìn ngữ nghĩa khác nhau (`expand_query`) giúp tìm kiếm toàn diện hơn.
   - **Multi-Query Retrieval & Deduplication**: Truy xuất song song cho các biến thể truy vấn và tự động khử trùng lặp (deduplicate) các evidence chunks dựa trên `doc_name`, `page_number` và `text`.
   - **Self-Reflection / Corrective RAG (CRAG)**: Đánh giá độ tin cậy của tài liệu truy xuất thông qua ngưỡng liên quan (`relevance_threshold`). Nếu điểm số thấp, hệ thống tự động kích hoạt vòng lặp viết lại truy vấn (Query Rewriting) và tái truy xuất tối đa `max_query_iterations` lần.
   - **Citation Grounding**: Cơ chế hậu kiểm nghiêm ngặt, đối chiếu từng trích dẫn trong câu trả lời với tập chunk tài liệu thực tế thu thập được, loại bỏ hoàn toàn các trích dẫn bịa đặt (hallucinated citations).
   - **Abstention dứt khoát**: Từ chối trả lời nếu sau các lần tái truy xuất vẫn không tìm thấy bằng chứng thỏa mãn độ tin cậy (`"Tôi không tìm thấy thông tin này trong tài liệu được cung cấp."`).

2. **Multi-turn Conversational Memory & Dynamic Session Management**:
   - **History-aware Contextualizer**: Node `rephrase_question` phân tích ngữ cảnh lịch sử hội thoại gần nhất và viết lại các câu hỏi kế tiếp mơ hồ (ví dụ: *"Áp suất của nó là bao nhiêu?"* -> *"Áp suất làm việc tối đa của máy bơm công nghiệp ly tâm là bao nhiêu?"*) để truy xuất chính xác tài liệu liên quan mà vẫn bảo toàn câu hỏi nguyên bản của người dùng trên giao diện.
   - **Persistent PostgreSQL Session Store**: Lưu trữ phiên và tin nhắn bền vững trong PostgreSQL (schema quản lý bằng Alembic, foreign key cascade deletion khi xóa phiên), tích hợp cơ chế sliding window context giới hạn số lượt hội thoại gần nhất nạp vào prompt nhằm tối ưu hóa chi phí token.
   - **Automatic Session Title Generation**: Tự động tạo tiêu đề ngắn gọn từ câu hỏi đầu tiên của người dùng khi khởi tạo phiên mới.
   - **Giao diện React SPA**: Quản lý danh sách cuộc trò chuyện gần đây ở Sidebar (chọn, chuyển đổi, xóa phiên) với trạng thái lưu trữ bền vững.

3. **Persistent Raw File Storage & Filename Deduplication**:
   - Lưu trữ an toàn các tệp tài liệu nguyên bản vào thư mục `data/uploads/`.
   - **Filename Deduplication**: Kiểm tra tệp đã tồn tại trước khi xử lý. Nếu tệp đã có trong hệ thống, backend phản hồi trạng thái `already_exists` và bỏ qua (skip) toàn bộ chu trình phân trang, chunking và embedding vào Qdrant, giúp tiết kiệm tối đa tài nguyên tính toán và ngăn ngừa nhiễu vector.

4. **Interactive In-Browser Citations & Safe File Serving**:
   - Endpoint an toàn `GET /api/v1/files/{filename}` phục vụ tệp trực tiếp trong trình duyệt (`inline` viewing) với cơ chế bảo mật ngăn chặn tấn công Path Traversal (`is_relative_to`).
   - Hỗ trợ fragment nhảy trang chính xác (`#page={page}`): Người dùng bấm vào badge trích dẫn hoặc bằng chứng truy xuất sẽ mở tài liệu trong tab mới và tự động cuộn đến đúng trang chứa thông tin (hỗ trợ native trên PDF viewer của Chrome, Edge, Safari, Firefox).

5. **Multi-format Document Processing & OCR Fallback**:
   - Hỗ trợ đa dạng định dạng tài liệu kỹ thuật: **PDF** (`.pdf`), **Word** (`.docx`), **Text** (`.txt`), và **Ảnh** (`.png`, `.jpg`, `.jpeg`).
   - **PDF (PyMuPDF + RapidOCR)**: Tự động trích xuất trang văn bản số (digital text). Nếu mật độ văn bản thấp (< 50 ký tự, như tài liệu scan, bản vẽ, sơ đồ), tự động render ảnh 300 DPI và kích hoạt **RapidOCR** để nhận diện ký tự quang học.
   - **Word (DOCX)**: Trích xuất đoạn văn bản cấu trúc qua `python-docx` kết hợp phân trang logic (~2.000 ký tự/trang, `logical_page_size = 2000`).
   - **Text (TXT)**: Đọc văn bản thuần hỗ trợ fallback bảng mã (UTF-8, Latin-1) kèm phân trang logic (~2.000 ký tự/trang, `logical_page_size = 2000`).
   - **Ảnh kỹ thuật (PNG, JPG, JPEG)**: Nhận diện nội dung chữ trực tiếp từ ảnh qua RapidOCR engine (gán trang mặc định là 1).

6. **Multi-file Batch Upload & Trực quan hóa tiến độ**:
   - Tải lên đồng thời nhiều tệp tài liệu trong một lượt thao tác qua giao diện React SPA với cơ chế xử lý lỗi độc lập cho từng file.
   - Theo dõi trạng thái trực tiếp theo thời gian thực (tổng số tệp, thành công, đã tồn tại / trùng lặp, thất bại, và tổng số chunk đã nạp vào vector database).

7. **Chunking bảo toàn số trang & metadata**:
   - Phân chia văn bản theo **token** của chính tokenizer embedding (mặc định 400 token, overlap 50), luôn nằm gọn trong `EMBEDDING_MAX_SEQ_LENGTH` (chừa 64 token cho prefix query). Khi không có tokenizer, fallback về chế độ ký tự (1.200 ký tự, overlap 200).
   - Giữ nguyên `doc_name` và `page_number` (1-indexed) ở từng chunk bất kể tài liệu là PDF, DOCX, TXT hay Ảnh.

8. **Vector Database (Qdrant server, Cloud hoặc nhúng)**:
   - Embedding đa ngữ Việt–Anh `intfloat/multilingual-e5-large-instruct` (1024 chiều, chuẩn hoá) với prefix instruct cho query; reranker `BAAI/bge-reranker-v2-m3`.
   - Khởi động sẽ báo lỗi ngay nếu số chiều collection không khớp model. Sau khi đổi `EMBEDDING_MODEL`, chạy `python scripts/reindex.py --recreate --yes` (hoặc đổi `QDRANT_COLLECTION` sang collection mới rồi chạy `python scripts/reindex.py`). Dùng `--dry-run` để xem trước số chunk.
   - Mặc định chạy Qdrant server trong Docker (`docker compose up -d qdrant`, `QDRANT_URL=http://localhost:6333`, dashboard tại http://localhost:6333/dashboard). Cũng kết nối được Qdrant Cloud (`QDRANT_URL`, `QDRANT_API_KEY`), hoặc để trống `QDRANT_URL` để dùng Qdrant nhúng lưu tại `QDRANT_PATH`.
   - Ở chế độ server, collection mới tự có payload index cho `doc_name` và `metadata.doc_version` (bộ lọc khi xoá/đổi phiên bản).

9. **Evaluation Suite (trên tài liệu thật, không cần ground truth viết tay)**:
   - **Synthetic QA**: LLM sinh một câu hỏi cho mỗi trang trong `data/uploads/`; trang nguồn chính là nhãn → đo `Recall@K`, `MRR@5` cho từng tầng dense / hybrid / rerank.
   - **LLM-as-judge**: top-5 của các cấu hình được gộp, xáo trộn và chấm mù 0/1/2 → `precision@5`, `nDCG@5`, `hit@5`, tỷ lệ thắng/thua.
   - Mỗi cấu hình được index lại riêng trong Qdrant tạm, không đụng collection production.

10. **gRPC Retrieval Service**:
   - Định nghĩa API hợp đồng bằng Protocol Buffers (`proto/retrieval.proto`).
   - Cung cấp `start_grpc_server` và `GrpcRetriever` adapter. Chuyển đổi giữa chạy local và gRPC chỉ bằng 1 biến môi trường `RETRIEVAL_MODE=grpc`.

11. **Giao diện Web Hiện Đại (React SPA Obsidian UI)**:
    - Thiết kế Dark Mode tối giản (Obsidian theme), font chữ kỹ thuật sắc nét, giảm mỏi mắt khi đọc tài liệu dài.
    - **Split-view Document Viewer**: Xem tài liệu PDF/văn bản trực tiếp bên cạnh khung chat; nhấp vào badge trích dẫn sẽ tự động mở panel tài liệu và cuộn đến đúng trang (`#page={page}`).
    - **Interactive Citations & Reasoning Steps**: Badge trích dẫn tương tác một chạm, hộp các bước suy luận Agentic RAG và chi tiết bằng chứng đối sánh (Evidence Chunks với Cosine score) có thể thu gọn/mở rộng.
    - **Render Công thức Toán học LaTeX & Markdown**: Hỗ trợ toàn diện công thức toán học qua KaTeX (`$x$`, `$$x$$`) và định dạng GitHub Flavored Markdown (bảng thông số kỹ thuật, code block, checklist).
    - **Quản lý tài liệu & Batch Upload**: Kéo thả, tải lên đồng thời nhiều tệp với tiến độ thời gian thực, xóa tài liệu khỏi index/đĩa cứng. Số đoạn ngữ cảnh đưa vào LLM do hệ thống tự chọn (`RERANK_TOP_K`), người dùng không cần chỉnh.
    - **Thiết kế Responsive**: Tự động co giãn mượt mà trên thiết bị di động, tablet và desktop.

12. **Nạp dữ liệu đa nguồn, tăng dần (Multi-source Incremental Ingestion)**:
    - Connector cho **thư mục** (`data/sources/`), **S3-compatible** (AWS S3, SeaweedFS, MinIO…) và **web** (sitemap hoặc danh sách URL, tôn trọng `robots.txt`, giới hạn tốc độ, conditional GET bằng ETag/Last-Modified).
    - **Sync tăng dần**: so fingerprint của từng item (mtime+size / ETag / validator HTTP) với lần trước → chỉ tải và nạp lại item mới hoặc đổi; item biến mất khỏi nguồn bị xoá khỏi index. Nguồn trả về rỗng bất thường sẽ không xoá gì (trừ khi bật `allow_empty`).
    - **Worker riêng + hàng đợi trên Postgres** (`SELECT … FOR UPDATE SKIP LOCKED`, heartbeat, job treo quá 5 phút bị đánh dấu failed) — không cần message broker. Lịch sync theo `schedule_minutes`, hoặc bấm sync thủ công trong tab **Nguồn**.
    - API luôn thấy index mới: worker ghi xong thì `NOTIFY index_changed`, API `LISTEN` và nạp lại BM25 cho đúng tài liệu đó.
    - Lineage: mỗi lần sync là job OpenLineage `sync_<connector>`, là parent run của các job `ingest_document` nó sinh ra; `ingestion_runs.sync_job_id` nối câu trả lời về tận lần sync.

13. **MCP server cho Claude Code (Model Context Protocol)**:
    - Service `mcp` (streamable HTTP, `http://localhost:8765/mcp`) đưa hệ thống RAG thành các tool cho AI client: tìm đoạn tài liệu, hỏi đáp có trích dẫn, xem version, lineage và trạng thái nguồn.
    - Chỉ là lớp mỏng gọi API qua HTTP (không nạp model); endpoint mới `POST /api/v1/search` cho tìm kiếm không gọi LLM.
    - Mặc định chỉ có tool đọc; `sync_connector` bật bằng `MCP_ENABLE_WRITE_TOOLS=true`. Chỉ mở trên loopback, chống DNS rebinding, token tuỳ chọn.

---

## 3. Cài đặt & Khởi động nhanh (Quickstart)

### Yêu cầu môi trường
- Python 3.10 trở lên (khuyến nghị Python 3.12).
- Node.js 18 trở lên và npm (dành cho React Frontend).
- MacOS / Linux / Windows.

### 1. Khởi tạo môi trường ảo và cài đặt thư viện
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. Khởi động PostgreSQL, Qdrant và tạo schema
```bash
docker compose up -d postgres qdrant   # Postgres 16 + Qdrant (OrbStack / Docker Desktop)
alembic upgrade head                   # tạo/cập nhật schema (0001_initial → 0002_lineage)

# Đã dùng bản SQLite cũ? Chuyển dữ liệu sang Postgres (chạy lại nhiều lần vẫn an toàn):
python scripts/migrate_sqlite_to_postgres.py --dry-run
python scripts/migrate_sqlite_to_postgres.py
python scripts/migrate_sqlite_to_postgres.py --reingest   # nạp lại tài liệu cũ để có lineage đầy đủ (hỏi trước khi ghi Qdrant)
```

### 3. Cấu hình biến môi trường
Tạo file `.env` tại thư mục gốc (nếu dùng Gemini hoặc OpenAI API):
```env
DATABASE_URL="postgresql://rag:rag@localhost:5432/rag"
OPENLINEAGE_URL=""                 # vd. http://localhost:5000 để gửi lineage sang Marquez
APP_NAME="Document Q&A Assistant"
LLM_PROVIDER="gemini"             # hoặc "openai", "mock"
GEMINI_API_KEY="your-gemini-api-key"
OPENAI_API_KEY="your-openai-api-key"
RETRIEVAL_MODE="local"            # "local" hoặc "grpc"
GRPC_PORT=50051
UPLOAD_DIR="data/uploads"          # Thư mục lưu trữ tài liệu gốc
API_KEY=""                         # Bật xác thực API (X-API-Key); đặt ở đây để service mcp cũng nhận được
MCP_AUTH_TOKEN=""                  # Token tuỳ chọn cho MCP server (xem 7.3e)
MCP_ENABLE_WRITE_TOOLS=false       # true để bật tool sync_connector
```

### 4. Đánh giá retrieval trên tài liệu thật
```bash
# A. Sinh bộ câu hỏi từ data/uploads -> data/eval/synthetic_qa.json (cần GEMINI_API_KEY)
python scripts/build_synthetic_qa.py            # --resume để sinh bù trang bị lỗi rate limit

# A + B. So sánh các cấu hình model -> data/eval/reports/compare-<timestamp>.md/.json
python scripts/compare_models.py                # mặc định: old (MiniLM) vs new (e5)
python scripts/compare_models.py --no-judge     # chỉ chấm theo nhãn, không gọi LLM
python scripts/compare_models.py --configs '[{"name":"x","embedding":"...","reranker":"..."}]'
```
Bộ câu hỏi, báo cáo và cache trang (`data/eval/`) chứa trích đoạn tài liệu nên không được commit. Gemini free tier giới hạn 15 request/phút; script tự giới hạn ở `--rpm 14`.

### 5. Khởi chạy FastAPI Backend
```bash
.venv/bin/uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload
```
- API Docs Swagger: [http://localhost:8000/docs](http://localhost:8000/docs)
- Health Check: `GET http://localhost:8000/api/v1/health`

### 6. Khởi chạy React SPA Frontend (Khuyến nghị / Primary UI)
Mở một terminal mới và chạy:
```bash
cd frontend
npm install
npm run dev
```
- Truy cập giao diện tại: [http://localhost:5173](http://localhost:5173)
- **Đóng gói Production Build:**
  ```bash
  cd frontend
  npm run build
  ```
  Tệp build tĩnh sẵn sàng phục vụ sẽ được xuất bản tại thư mục `frontend/dist/`.
- **Chạy bộ kiểm thử Frontend (Vitest):**
  ```bash
  cd frontend
  npm run test -- --run
  ```

### 7. Sử dụng API RESTful

#### 7.1. Upload tài liệu (Lưu file & Khử trùng lặp)
Endpoint `/api/v1/upload` tiếp nhận 1 tệp mỗi lượt yêu cầu (`multipart/form-data`). File được lưu vào `data/uploads/`. Nếu tên file đã tồn tại, API trả về `status: "already_exists"` và bỏ qua việc tạo vector mới.

```bash
# Upload file PDF
curl -X POST "http://localhost:8000/api/v1/upload" \
  -H "accept: application/json" \
  -F "file=@path/to/document.pdf"

# Upload file Word (.docx)
curl -X POST "http://localhost:8000/api/v1/upload" \
  -H "accept: application/json" \
  -F "file=@path/to/document.docx"

# Upload file Text (.txt)
curl -X POST "http://localhost:8000/api/v1/upload" \
  -H "accept: application/json" \
  -F "file=@path/to/notes.txt"

# Upload ảnh kỹ thuật hoặc bản scan (.png, .jpg, .jpeg)
curl -X POST "http://localhost:8000/api/v1/upload" \
  -H "accept: application/json" \
  -F "file=@path/to/diagram.png"
```

Phản hồi mẫu:
```json
{
  "filename": "may_bom_cong_nghiep.pdf",
  "status": "uploaded",
  "chunks_indexed": 12,
  "message": "Successfully indexed 12 chunks from may_bom_cong_nghiep.pdf"
}
```
*(Nếu tệp đã tồn tại: `"status": "already_exists"`, `"chunks_indexed": 0`)*

#### 7.2. Danh sách tài liệu đã lưu trữ
Lấy danh sách tất cả các tài liệu hiện đang được lưu trữ trong hệ thống:
```bash
curl -X GET "http://localhost:8000/api/v1/files"
```
Phản hồi mẫu:
```json
{
  "files": [
    {
      "filename": "may_bom_cong_nghiep.pdf",
      "size_bytes": 1048576,
      "uploaded_at": "2026-10-31T10:00:00Z"
    }
  ]
}
```

#### 7.3. Xem tài liệu an toàn trong trình duyệt (Inline Viewing & Jump to Page)
Mở trực tiếp tài liệu trong trình duyệt, kèm hỗ trợ nhảy đến số trang mong muốn thông qua URL hash:
```
http://localhost:8000/api/v1/files/may_bom_cong_nghiep.pdf#page=3
```
Endpoint bảo vệ an toàn tuyệt đối chống tấn công Path Traversal: các yêu cầu chứa đường dẫn bất thường (ví dụ: `../etc/passwd`) sẽ bị từ chối với mã lỗi `400 Bad Request`.

#### 7.3b. Khử trùng lặp theo nội dung, phiên bản tài liệu & chỉ số chất lượng nạp

Mỗi file upload được băm **SHA-256** và đăng ký vào registry PostgreSQL (bảng `document_versions`):

| Tình huống | Kết quả |
|---|---|
| Cùng tên, cùng nội dung | `already_exists` |
| Cùng tên, **nội dung khác** | `updated` — chunk cũ bị xoá, tài liệu thành **version N+1** (bản cũ đánh dấu `superseded`) |
| Tên khác, nội dung trùng tài liệu đang active | `already_exists` + `duplicate_of` |
| Mới hoàn toàn | `success` (version 1) |

Mọi chunk lưu thêm `content_hash` và `doc_version` trong metadata. Mỗi lần nạp tính các chỉ số chất lượng (tỉ lệ trang rỗng, tỉ lệ OCR, chunk trùng, chunk quá ngắn, token trung bình) kèm cảnh báo (`warnings`).

```bash
curl http://localhost:8000/api/v1/documents/may_bom.pdf/versions   # lịch sử version + hash + chất lượng
curl http://localhost:8000/api/v1/ingestion/metrics                # tổng hợp sức khỏe nạp dữ liệu
```

**Cập nhật an toàn khi lỗi.** Mỗi phiên bản giữ một bản sao bất biến của file gốc tại `data/uploads/.versions/<sha256>.<ext>`. Chunk của phiên bản mới được index song song với phiên bản đang chạy; chỉ sau khi phiên bản mới commit vào Postgres thì chunk cũ mới bị xoá và file phục vụ mới được thay. Nếu bất kỳ bước nào lỗi, phiên bản đang chạy giữ nguyên (chunk, file, trạng thái `active`). Hai lần upload cùng tên chạy đồng thời được tuần tự hoá bằng Postgres advisory lock.

**Tự sửa khi khởi động.** Khi API khởi động, các ingestion run còn kẹt ở `running` (do process bị dừng giữa chừng) được đánh dấu `failed`, và chunk không thuộc phiên bản `active` nào bị xoá khỏi index. Bước này giả định API chạy **một worker**; chạy nhiều worker cùng lúc có thể đánh dấu nhầm run đang chạy của worker khác.

#### 7.3c. Data Lineage: truy vết câu trả lời về tận nguồn

```
Câu trả lời (message_id)
  └─ answer_retrievals: chunk đã dùng (thứ hạng, điểm, có được trích dẫn)
       └─ chunks: nội dung chunk (Postgres là bản ghi gốc, Qdrant chỉ là chỉ mục)
            └─ document_versions: phiên bản, SHA-256, chỉ số chất lượng, thời điểm nạp
                 └─ ingestion_runs: lần nạp (running/succeeded/failed/skipped, lỗi)
                      ├─ sources: file gốc bất biến (.versions/<sha256>), tên file upload
                      └─ sync_jobs → connectors: lần sync nào của nguồn nào đã nạp (connector, sync_job_id)
```

`POST /api/v1/query` trả thêm `message_id`. Truy vết xuôi và ngược:

```bash
# Câu trả lời này dựa trên chunk nào, phiên bản nào, file gốc nào?
curl http://localhost:8000/api/v1/messages/<message_id>/lineage

# Phiên bản 1 của tài liệu bị phát hiện sai: những câu trả lời nào đã dùng nó?
curl "http://localhost:8000/api/v1/documents/may_bom.pdf/versions/1/usages?limit=20&offset=0"
```

Lineage vẫn đọc được sau khi tài liệu được cập nhật hoặc bị xoá (chunk và file `.versions/` được giữ lại). Tin nhắn tạo trước khi có lineage trả `lineage_available: false`.

**OpenLineage + Marquez.** Mỗi lần nạp phát sự kiện `START` → `COMPLETE`/`FAIL` cho job `ingest_document` (input: file nguồn `file://…/.versions/<sha256>`, output: collection `qdrant://…`, kèm facet `outputStatistics.rowCount` và facet tuỳ biến `ragIngestionQuality`). Gửi ở luồng nền, lỗi chỉ ghi log, không bao giờ làm hỏng việc nạp.

```bash
docker compose --profile lineage up -d postgres marquez marquez-web
export OPENLINEAGE_URL=http://localhost:5000      # trong compose: http://marquez:5000
# Upload tài liệu, rồi mở http://localhost:3000 → namespace "agentic-rag" → job "ingest_document"
```

#### 7.3d. Nguồn dữ liệu (Connectors) & sync tăng dần

```bash
docker compose up -d --build              # gồm s3 (SeaweedFS :8333), s3-init (bucket rag-docs), worker
python scripts/seed_connectors.py          # tạo demo-folder, s3-docs (15 phút), fastapi-docs (60 phút); chạy lại an toàn

# Thả tài liệu vào nguồn:
cp manual.pdf data/sources/demo/                                   # demo-folder
AWS_ACCESS_KEY_ID=ragdev AWS_SECRET_ACCESS_KEY=ragdev-secret \
  aws --endpoint-url http://localhost:8333 s3 cp manual.pdf s3://rag-docs/   # s3-docs

curl -X POST http://localhost:8000/api/v1/connectors/<id>/sync     # sync ngay (thử lại cả item lỗi)
curl http://localhost:8000/api/v1/connectors                       # trạng thái + job gần nhất
curl http://localhost:8000/api/v1/connectors/<id>/jobs             # lịch sử job (added/updated/unchanged/deleted/failed/skipped)
```

Tạo connector riêng: `POST /api/v1/connectors` với `kind` là `folder` (`path` tương đối trong `SOURCES_ROOT`), `s3` (`bucket`, `prefix`, `endpoint_url`, `region`, `credentials_env`) hoặc `web` (`sitemap_url` hoặc `urls`, `max_pages`, `min_interval_s`). **Không bao giờ gửi khoá bí mật trong config**: `credentials_env: "ACME"` nghĩa là worker đọc `ACME_ACCESS_KEY` / `ACME_SECRET_KEY` từ biến môi trường. Trường định danh nguồn (path, bucket, prefix, endpoint, sitemap, urls) không sửa được — xoá rồi tạo lại. `DELETE /api/v1/connectors/<id>` xếp job xoá toàn bộ tài liệu của nguồn. Tài liệu do connector quản lý không thể upload đè hay xoá qua `/files` (409).

#### 7.3e. Dùng với Claude Code (MCP server)

Service `mcp` đưa hệ thống RAG thành các tool cho AI agent: Claude Code, hoặc bất kỳ client MCP nào hỗ trợ streamable HTTP. Nó chỉ là lớp mỏng gọi API qua HTTP: không nạp model, và đi qua cùng lớp xác thực, rate limit của API.

```
Claude Code ──MCP (streamable HTTP)──▶ mcp :8765 ──HTTP REST──▶ api :8000 ──▶ Qdrant / PostgreSQL
```

**1. Chạy stack và kiểm tra**
```bash
docker compose up -d --build     # gồm service mcp, chỉ publish trên 127.0.0.1:8765
docker compose ps mcp            # trạng thái Up
docker compose logs mcp          # "Uvicorn running on http://0.0.0.0:8765"
```
Lần đầu khởi động, API cần một lúc để nạp model. Trong lúc đó tool trả về "API not ready yet (503), retry shortly".

**2. Thêm vào Claude Code (chỉ làm một lần)**
```bash
claude mcp add --transport http -s user rag http://localhost:8765/mcp   # -s user: dùng được ở mọi thư mục
claude mcp list                                                         # rag ... ✔ Connected
```
Mở một phiên Claude Code mới, gõ `/mcp` để xem các tool. Muốn gỡ thì chạy `claude mcp remove rag -s user`.

Nếu đặt `MCP_AUTH_TOKEN` trong `.env`, cần `export` biến này trong shell trước, vì shell không tự đọc `.env`:
```bash
export MCP_AUTH_TOKEN=...        # cùng giá trị với .env
claude mcp add --transport http -s user rag http://localhost:8765/mcp --header "Authorization: Bearer $MCP_AUTH_TOKEN"
```

**3. Hỏi thử trong Claude Code**
- "Tìm trong tài liệu: áp suất tối đa của máy bơm là bao nhiêu?" → `search_documents`
- "Hỏi RAG câu đó, rồi cho xem lineage của câu trả lời" → `ask` rồi `get_lineage`
- "Các nguồn dữ liệu sync lần cuối khi nào, có lỗi không?" → `list_connectors`

| Tool | Làm gì |
|---|---|
| `search_documents(query, top_k=5)` | Đoạn tài liệu liên quan nhất (hybrid + rerank, không gọi LLM): tài liệu, trang, version, điểm, nội dung (cắt ở 1.500 ký tự) |
| `ask(question, session_id?)` | Câu trả lời có trích dẫn, hoặc từ chối khi thiếu bằng chứng; trả `message_id` để tra lineage và `session_id` để hỏi tiếp |
| `list_documents()` / `get_document_versions(doc_name)` | Danh sách tài liệu (kèm connector) / các version và trạng thái |
| `get_lineage(message_id)` | Câu trả lời → chunk → version → ingestion run → sync job / connector |
| `list_connectors()` / `get_sync_job(job_id)` | Trạng thái nguồn dữ liệu (không bao giờ trả config) / chi tiết một job |
| `sync_connector(name)` | Chỉ có khi `MCP_ENABLE_WRITE_TOOLS=true`: xếp job sync cho nguồn |

**Cấu hình** (đặt trong `.env`, rồi chạy `docker compose up -d mcp`):

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `API_KEY` | trống | Nếu API bật khoá, `mcp` tự gửi kèm. Phải đặt trong `.env`, không chỉ trong `api.environment`, thì service `mcp` mới nhận được |
| `MCP_AUTH_TOKEN` | trống | Khi đặt, client phải gửi `Authorization: Bearer <token>` |
| `MCP_ENABLE_WRITE_TOOLS` | `false` | `true` để có tool `sync_connector` |

**Bảo mật:**
- Chỉ publish trên loopback (`127.0.0.1`).
- Request có Host lạ bị từ chối với mã 421 (chống DNS rebinding).
- Tool không bao giờ trả config connector hay secret.
- Mặc định chỉ có tool đọc.

**Tìm kiếm không gọi LLM qua REST.** Tool `search_documents` dùng endpoint này; bạn cũng có thể gọi trực tiếp:
```bash
curl -s -X POST http://localhost:8000/api/v1/search \
  -H "Content-Type: application/json" \
  -d '{"query": "áp suất tối đa", "top_k": 3}'
# {"hits":[{"doc_name":"tài liệu máy bơm.pdf","page_number":65,"version":1,"text":"...","score":0.074}, ...]}
```
`top_k` từ 1 đến 20. Index trống thì trả `{"hits": []}`. `score` là điểm rerank, chỉ có ý nghĩa để so thứ hạng giữa các kết quả, không phải xác suất.

**Xử lý lỗi thường gặp**

| Hiện tượng | Cách xử lý |
|---|---|
| "API not ready yet (503)" | API đang nạp model, đợi 1–2 phút |
| "API rejected the API key" | Đặt `API_KEY` trong `.env`, rồi chạy `docker compose up -d mcp` |
| `claude mcp list` báo không kết nối được | Stack chưa chạy: `docker compose up -d` |
| HTTP 421 | Gọi bằng `localhost` hoặc `127.0.0.1`, không dùng IP LAN hay tên máy khác |
| Không thấy tool mới sau khi đổi cấu hình | `docker compose up -d mcp`, rồi mở phiên Claude Code mới |

Khi bật `RATE_LIMIT_RPM`, mọi lời gọi từ `mcp` dùng chung hạn mức của một IP (IP của container).

#### 7.4. Đặt câu hỏi Q&A (Kích hoạt Agentic RAG & Ngữ cảnh Đa lượt)
Gửi câu hỏi tới hệ thống để thực thi quy trình Agentic RAG (Contextualizer -> Query Expansion -> Corrective Retrieval -> Reflection -> Grounding):
- Truyền `session_id` để duy trì mạch hội thoại đa lượt (multi-turn context). Nếu `session_id` là `null` hoặc không truyền, hệ thống sẽ tự động tạo một phiên trò chuyện mới và trả về `session_id` trong phản hồi.
- Khi có ngữ cảnh trước đó, hệ thống tự động viết lại câu hỏi kế tiếp mơ hồ thành câu hỏi độc lập (`standalone_question`) để truy vấn tài liệu chính xác nhất.

```bash
# Lượt hỏi 1: Khởi tạo phiên mới (hoặc truyền session_id cụ thể)
curl -X POST "http://localhost:8000/api/v1/query" \
  -H "Content-Type: application/json" \
  -d '{
    "question": "Những nguyên nhân nào khiến áp suất đầu ra của máy bơm giảm?"
  }'
```
Phản hồi mẫu:
```json
{
  "answer": "Theo tài liệu kỹ thuật, áp suất đầu ra của máy bơm giảm do các nguyên nhân sau: cánh bơm bị mòn, rò rỉ tại vòng đệm và đường ống hút bị tắc nghẽn [Tài liệu: may_bom_cong_nghiep.pdf, Trang 3].",
  "citations": [
    {
      "doc_name": "may_bom_cong_nghiep.pdf",
      "page_number": 3
    }
  ],
  "abstained": false,
  "retrieved_chunks": [
    {
      "chunk": {
        "chunk_id": "chunk_123",
        "doc_name": "may_bom_cong_nghiep.pdf",
        "page_number": 3,
        "text": "Sự cố suy giảm áp suất: Nguyên nhân chính bao gồm mài mòn cánh bơm..."
      },
      "score": 0.89
    }
  ],
  "reasoning_steps": [
    "Khởi tạo phiên hội thoại mới: a1b2c3d4-...",
    "Mở rộng truy vấn thành 3 góc nhìn kỹ thuật",
    "Truy xuất và hợp nhất các đoạn bằng chứng liên quan",
    "Tự phản chiếu: Đạt ngưỡng liên quan 0.89 >= 0.70",
    "Hậu kiểm trích dẫn và tổng hợp câu trả lời"
  ],
  "standalone_question": "Những nguyên nhân nào khiến áp suất đầu ra của máy bơm giảm?",
  "session_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
}
```

```bash
# Lượt hỏi 2 (Follow-up): Tái sử dụng session_id vừa nhận được
curl -X POST "http://localhost:8000/api/v1/query" \
  -H "Content-Type: application/json" \
  -d '{
    "question": "Cách khắc phục nguyên nhân thứ nhất như thế nào?",
    "session_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
  }'
```

*(Hệ thống sẽ tự động ngữ cảnh hóa câu hỏi thành: "Cách khắc phục tình trạng cánh bơm bị mòn của máy bơm như thế nào?" và truy xuất trả lời chính xác dựa trên tài liệu).*

#### 7.5. Quản lý phiên hội thoại (Conversational Session API)

##### 7.5.1. Lấy danh sách tất cả các phiên hội thoại
Lấy danh sách các phiên trò chuyện, sắp xếp theo thời gian cập nhật mới nhất (`updated_at` giảm dần).
Hỗ trợ tham số truy vấn tùy chọn `limit` (mặc định 50, từ 1 đến 200).

```bash
curl -X GET "http://localhost:8000/api/v1/sessions?limit=20"
```

Phản hồi mẫu:
```json
{
  "sessions": [
    {
      "id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
      "title": "Những nguyên nhân khiến áp suất máy bơm giảm",
      "created_at": "2026-11-01T13:00:00+00:00",
      "updated_at": "2026-11-01T13:05:00+00:00"
    }
  ]
}
```

##### 7.5.2. Lấy chi tiết phiên hội thoại & lịch sử tin nhắn
Truy xuất thông tin chi tiết một phiên cùng toàn bộ lịch sử tin nhắn đã gửi giữa người dùng và trợ lý:

```bash
curl -X GET "http://localhost:8000/api/v1/sessions/a1b2c3d4-e5f6-7890-abcd-ef1234567890"
```

Phản hồi mẫu:
```json
{
  "session": {
    "id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
    "title": "Những nguyên nhân khiến áp suất máy bơm giảm",
    "created_at": "2026-11-01T13:00:00+00:00",
    "updated_at": "2026-11-01T13:05:00+00:00"
  },
  "messages": [
    {
      "role": "user",
      "content": "Những nguyên nhân nào khiến áp suất đầu ra của máy bơm giảm?",
      "created_at": "2026-11-01T13:00:00+00:00"
    },
    {
      "role": "assistant",
      "content": "Theo tài liệu kỹ thuật, áp suất đầu ra giảm do...",
      "citations": [
        {
          "doc_name": "may_bom_cong_nghiep.pdf",
          "page_number": 3
        }
      ],
      "reasoning_steps": [
        "Mở rộng truy vấn thành 3 góc nhìn kỹ thuật",
        "Truy xuất và kiểm tra ngưỡng liên quan"
      ],
      "created_at": "2026-11-01T13:00:02+00:00"
    }
  ]
}
```

##### 7.5.3. Xóa phiên hội thoại
Xóa hoàn toàn phiên hội thoại và tự động xóa toàn bộ tin nhắn liên quan trong cơ sở dữ liệu (`ON DELETE CASCADE`):

```bash
curl -X DELETE "http://localhost:8000/api/v1/sessions/a1b2c3d4-e5f6-7890-abcd-ef1234567890"
```

Phản hồi mẫu:
```json
{
  "message": "Đã xóa thành công phiên hội thoại a1b2c3d4-e5f6-7890-abcd-ef1234567890."
}
```

---

## 4. Tách Retrieval ra server gRPC (tuỳ chọn)

Khi bạn muốn tách tầng Retrieval thành một process / service độc lập:

1. **Khởi động gRPC Retrieval Server:**
   ```python
   # Chạy server trên cổng 50051
   from src.retrieval.local import LocalRetriever
   from src.vector_store.embedding import EmbeddingModel
   from src.vector_store.qdrant_store import QdrantVectorStore
   from src.rpc.server import start_grpc_server

   embedder = EmbeddingModel()
   store = QdrantVectorStore(vector_size=embedder.dimension)
   retriever = LocalRetriever(embedder, store)
   server = start_grpc_server(retriever, port=50051)
   server.wait_for_termination()
   ```
   Hoặc chạy trực tiếp: `python -m src.rpc.server` (đọc cấu hình từ `.env`).

2. **Cấu hình FastAPI gọi qua gRPC:**
   Trong `.env`:
   ```env
   RETRIEVAL_MODE="grpc"
   GRPC_HOST="localhost"
   GRPC_PORT=50051
   ```
   FastAPI sẽ tự động kích hoạt `GrpcRetriever` để gửi RPC search query qua port 50051.

---

## 5. Kết quả đánh giá (Benchmark Results)

Đo ngày 2026-11-06 trên tài liệu thật (105 trang, 2 tài liệu), 102 câu hỏi synthetic, pipeline hybrid (dense + BM25, RRF) → rerank top-5:

| Chỉ số (sau rerank) | MiniLM-L6-v2 + bge-reranker-base | **multilingual-e5-large-instruct + bge-reranker-v2-m3** |
|---|---:|---:|
| Recall@1 | 34.3% | **60.8%** |
| Recall@3 | 59.8% | **76.5%** |
| Recall@5 | 69.6% | **82.4%** |
| MRR@5 | 0.471 | **0.688** |
| LLM judge hit@5 (≥1 đoạn trả lời trực tiếp) | 60.8% | **86.3%** |
| LLM judge nDCG@5 | 0.391 | **0.575** |
| Thắng / hoà (nDCG@5, 102 câu) | 28 | **65** / 9 hoà |
| Latency rerank / câu (20 ứng viên, EMBEDDING_DEVICE auto) | ~0.3 s | ~2.1 s |


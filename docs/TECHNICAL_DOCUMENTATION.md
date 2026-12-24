# Agentic RAG — Tài Liệu Kỹ Thuật (Technical Documentation)

> **Dự án:** Document Q&A Assistant — Hệ thống Hỏi Đáp Tài Liệu Kỹ Thuật Thông Minh  
> **Kiến trúc:** Agentic RAG (Adaptive & Corrective RAG) với LangGraph v2  
> **Phiên bản:** 2.1.0  
> **Ngày cập nhật:** 01/11/2026  

---

## Mục lục (Table of Contents)

1. [Tổng quan hệ thống (Executive Summary)](#1-tổng-quan-hệ-thống-executive-summary)
2. [Kiến trúc tổng thể (System Architecture)](#2-kiến-trúc-tổng-thể-system-architecture)
3. [Tầng tiền xử lý & Nạp dữ liệu (Ingestion Pipeline)](#3-tầng-tiền-xử-lý--nạp-dữ-liệu-ingestion-pipeline)
4. [Tầng lưu trữ & Cơ sở dữ liệu Vector (Storage & Vector Database)](#4-tầng-lưu-trữ--cơ-sở-dữ-liệu-vector-storage--vector-database)
5. [Tầng truy xuất phức hợp (Hybrid Retrieval Engine)](#5-tầng-truy-xuất-phức-hợp-hybrid-retrieval-engine)
6. [Động cơ Agentic RAG (LangGraph State Machine)](#6-động-cơ-agentic-rag-langgraph-state-machine)
7. [Các giải pháp xử lý chuyên sâu & Tối ưu hóa (Technical Innovations)](#7-các-giải-pháp-xử-lý-chuyên-sâu--tối-ưu-hóa-technical-innovations)
8. [Tầng giao tiếp & API (FastAPI & gRPC Interfaces)](#8-tầng-giao-tiếp--api-fastapi--grpc-interfaces)
9. [Giao diện người dùng (React SPA Obsidian UI)](#9-giao-diện-người-dùng-react-spa-obsidian-ui)
10. [Hướng dẫn cấu hình & Triển khai (Configuration & Deployment)](#10-hướng-dẫn-cấu-hình--triển-khai-configuration--deployment)
11. [Chiến lược kiểm thử & Đảm bảo chất lượng (Testing & QA)](#11-chiến-lược-kiểm-thử--đảm-bảo-chất-lượng-testing--qa)

---

## 1. Tổng quan hệ thống (Executive Summary)

### 1.1. Mục tiêu và Bài toán
Trong môi trường kỹ thuật, sản xuất và công nghiệp, các tài liệu hướng dẫn vận hành (O&M Manuals), tiêu chuẩn kỹ thuật (TCVN, ISO, IEC), bản vẽ máy móc và biên bản thử nghiệm có dung lượng lớn, cấu trúc phức tạp và chứa mật độ thông tin kỹ thuật cao. Các hệ thống RAG (Retrieval-Augmented Generation) truyền thống dạng Naive RAG thường gặp các lỗi nghiêm trọng:
- **Ảo giác thông tin (Hallucination):** Tự suy đoán thông số khi tài liệu không đề cập.
- **Mất ngữ cảnh với tài liệu scan:** Các tài liệu PDF scan qua OCR bị rụng dấu tiếng Việt hoặc sai ký tự, khiến tìm kiếm từ khóa thất bại.
- **Trích dẫn mập mờ:** Không chỉ rõ số trang cụ thể hoặc đường dẫn mở trực tiếp đến tài liệu.
- **Không tự sửa sai:** Khi kết quả truy xuất ban đầu không đủ thông tin, hệ thống sinh câu trả lời sai thay vì truy xuất lại.

**Document Q&A Assistant** giải quyết triệt để các vấn đề trên bằng kiến trúc **Agentic RAG (Adaptive & Corrective RAG)** khép kín được xây dựng trên nền tảng **LangGraph v2**, kết hợp tìm kiếm kết hợp (Hybrid Search), xếp hạng lại cục bộ (Cross-Encoder Reranking), đánh giá ngữ cảnh tự động (Sufficiency Grader), và cơ chế tự sửa lỗi trích dẫn (Citation Self-Correction Loop) với chốt chặn từ chối dứt khoát (*Abstention Guardrail*).

### 1.2. Các chỉ số kỹ thuật chính
- **Mô hình nhúng (Dense Embedding):** `intfloat/multilingual-e5-large-instruct` (1024 chiều, đa ngữ Việt–Anh, query dùng prefix `Instruct: ... Query:`).
- **Mô hình xếp hạng lại (Cross-Encoder):** `BAAI/bge-reranker-v2-m3` (đa ngữ, chạy cục bộ CPU/GPU/MPS).
- **Cơ sở dữ liệu Vector:** Qdrant (hỗ trợ cả Qdrant Cloud và In-Memory/Local Embedded).
- **Tìm kiếm từ khóa (Sparse Retrieval):** BM25Okapi tùy biến bảo toàn mã kỹ thuật và mở rộng không dấu (*Accent-Agnostic*).
- **Hợp nhất điểm số:** Reciprocal Rank Fusion (RRF, $k=60$).
- **LLM Engine:** Google Gemini (`gemini-3.5-flash-lite`, fallback `gemini-flash-lite-latest`) hoặc OpenAI (`gpt-4o-mini`).
- **Framework đồ thị tác tử:** LangGraph v2 (`StateGraph`).
- **Giao diện:** React SPA Dark Minimalist (Obsidian theme), FastAPI REST, MCP server cho AI agent, tuỳ chọn tách Retrieval ra server gRPC.

---

## 2. Kiến trúc tổng thể (System Architecture)

Hệ thống được thiết kế theo nguyên lý **Clean / Hexagonal Architecture**, phân tách độc lập giữa Core Domain Models, Business Logic, Retrieval Engines và Presentation Adapters. Backend được tổ chức thành các tầng rõ ràng với nguyên tắc **dependency chỉ chảy từ ngoài vào trong** (API → Application → Domain):

| Tầng | Thư mục | Trách nhiệm |
|---|---|---|
| **Domain** | `src/domain/` | Lỗi nghiệp vụ (`DomainError` hierarchy tự mang HTTP status). Không import FastAPI hay bất kỳ framework nào |
| **Application** | `src/application/` | Orchestration use-case: `ChatService` (resolve session → nạp lịch sử → gọi agent → persist lượt hội thoại), `IngestionService` (dedup → atomic write → extract/OCR → chunk → index → dọn dẹp khi lỗi), `SessionService` (list/detail/delete/batch-delete) |
| **Presentation** | `src/api/` | Router mỏng (parse request → gọi service → build response), `dependencies.py` (composition root request-scoped: các typed provider lắp service từ `app.state` qua `Depends`), `error_handlers.py` (map `DomainError` → HTTP contract `{"detail": ...}` tại một điểm duy nhất) |
| **Agent core** | `src/rag/` | LangGraph workflow 9 node, prompt, citation parsing (`extract_raw_citations`, `strip_citation_markers` là pure functions), guardrails |
| **Adapter / Infra** | `src/retrieval/`, `src/vector_store/`, `src/storage/`, `src/ingestion/` | Hiện thực hoá interface `BaseRetriever` (Hybrid RRF, BM25, Cross-Encoder, gRPC), Qdrant, PostgreSQL `SessionStore` / `DocumentRegistry` / `LineageStore` (Alembic), extractors |
| **Shared contracts** | `src/models.py`, `src/config.py` | Pydantic models dùng chung và `Settings` (Pydantic Settings + `.env`) |

```mermaid
flowchart TD
    subgraph UI ["Tầng Presentation (React SPA Frontend)"]
        ReactSPA["React SPA (Port 5173)\nObsidian Dark Theme"]
        APIClient["Typed API Client (Fetch REST)"]
        ReactSPA --> APIClient
    end

    subgraph Gateway ["Tầng API Gateway (FastAPI)"]
        FastAPIServer["FastAPI Server (Port 8000)"]
        UploadRoute["POST /api/v1/upload"]
        FilesRoute["GET /api/v1/files & /api/v1/files/{filename}"]
        QueryRoute["POST /api/v1/query"]
        FastAPIServer --> UploadRoute
        FastAPIServer --> FilesRoute
        FastAPIServer --> QueryRoute
    end

    subgraph Storage ["Tầng Lưu trữ Bền vững"]
        UploadDir[("Thư mục file gốc: data/uploads/\n(Khử trùng lặp SHA-256)")]
        QdrantDB[("Qdrant Vector Database\n(Collection: technical_documents)")]
    end

    subgraph Ingestion ["Tầng Xử lý & Trích xuất (Ingestion)"]
        DocExtractor["Unified DocumentExtractor"]
        PyMuPDFEngine["PyMuPDF (Text PDF)"]
        OCREngine["OcrEngine (Tesseract / RapidOCR)"]
        DocxExtractor["python-docx (DOCX)"]
        TxtExtractor["UTF-8/Chardet Extractor (TXT)"]
        SemanticChunker["Token-aware Chunker\n(400 tokens, overlap 50)"]
        
        DocExtractor --> PyMuPDFEngine
        DocExtractor --> OCREngine
        DocExtractor --> DocxExtractor
        DocExtractor --> TxtExtractor
        DocExtractor --> SemanticChunker
    end

    subgraph Retrieval ["Tầng Truy xuất Phức hợp (Hybrid Retrieval)"]
        LocalRetriever["LocalRetriever (Dense Embeddings)"]
        BM25Retriever["BM25Retriever (Accent-Agnostic Sparse)"]
        HybridRetriever["HybridRetriever (RRF k=60)"]
        CrossReranker["CrossEncoderReranker (bge-reranker-v2-m3)"]
        GrpcClient["GrpcRetriever (Optional Microservice)"]
        
        HybridRetriever --> LocalRetriever
        HybridRetriever --> BM25Retriever
        LocalRetriever --> QdrantDB
    end

    subgraph AgenticCore ["Tầng Động cơ Agentic RAG (LangGraph v2)"]
        LangGraph["LangGraph Workflow (9 Nodes)"]
        Router["1_router: Chitchat / Greeting"]
        QueryExp["2_expand_query: Multilingual/OCR Variations"]
        MultiRetrieve["3_hybrid_retrieve: RRF Fusion"]
        RerankNode["4_rerank: Cross-Encoder + Top Preservation"]
        GraderNode["5_grade_relevance: Context Sufficiency"]
        RewriteNode["6_rewrite_query: Feedback-guided"]
        GenNode["7_generate: Grounded Generation"]
        ValidateNode["8_validate_citations: Self-Correction"]
        AbstainNode["9_abstain: Guardrail Refusal"]
    end

    APIClient --> FastAPIServer
    UploadRoute --> UploadDir
    UploadRoute --> DocExtractor
    SemanticChunker --> QdrantDB
    SemanticChunker --> BM25Retriever
    QueryRoute --> LangGraph
    LangGraph --> HybridRetriever
    LangGraph --> CrossReranker
```

---

## 3. Tầng tiền xử lý & Nạp dữ liệu (Ingestion Pipeline)

Module ingestion (`src/ingestion/`) chịu trách nhiệm tiếp nhận tài liệu thô, nhận dạng định dạng, tách nội dung số hoặc OCR văn bản hình ảnh, chuẩn hóa mã ký tự tiếng Việt và phân đoạn ngữ nghĩa.

### 3.1. Trích xuất đa định dạng (`DocumentExtractor`)
- **PDF số:** Sử dụng [`PyMuPDF`](file:///Users/lehieu/Projects/personal/Agentic_RAG/src/ingestion/pdf_extractor.py) (`fitz`), đọc toàn bộ luồng ký tự trực tiếp theo từng trang.
- **PDF Scan / Ảnh chụp:** Khi số ký tự trên trang nhỏ hơn ngưỡng tối thiểu (`min_chars=10`), hệ thống tự động render trang PDF thành ảnh độ phân giải cao (300 DPI) và chuyển qua [`OcrEngine`](file:///Users/lehieu/Projects/personal/Agentic_RAG/src/ingestion/ocr_engine.py) (sử dụng Tesseract hoặc RapidOCR).
- **DOCX / TXT / Hình ảnh độc lập:** Hỗ trợ nạp trực tiếp file `.docx`, `.txt` (tự động nhận dạng bảng mã UTF-8 / Windows-1258 / CP1252), `.png`, `.jpg`, `.jpeg`.
- **Dung sai lỗi từng trang (*Per-page Fault Tolerance*):** Nếu 1 trang trong tài liệu 100 trang bị lỗi đọc, pipeline ghi nhận log cảnh báo và tiếp tục trích xuất 99 trang còn lại mà không làm crash tiến trình.

### 3.2. Chuẩn hóa mã Unicode (Unicode NFC Normalization)
Văn bản tiếng Việt từ các bộ gõ (Unikey, Vietkey) hoặc công cụ OCR thường tồn tại song song 2 bảng mã:
- **NFC (Precomposed - Dựng sẵn):** Ví dụ ký tự `ừ` (`\u1eeb`).
- **NFD (Decomposed - Tổ hợp):** Ký tự `u` kèm dấu móc và dấu huyền (`u\u031b\u0300`).

Hệ thống bắt buộc chuẩn hóa toàn bộ văn bản và tên file về chuẩn **NFC** thông qua:
```python
unicodedata.normalize("NFC", text)
```
Điều này ngăn chặn triệt để lỗi so khớp chuỗi không tìm thấy hoặc lỗi trích dẫn giả định giữa tên file nạp và tên file được truy vấn.

### 3.3. Phân đoạn văn bản bảo toàn ranh giới câu (`chunk_document`)
Thay vì cắt chuỗi thô theo số ký tự cứng nhắc (khiến từ hoặc câu bị đứt đoạn), hàm [`chunk_document`](file:///Users/lehieu/Projects/personal/Agentic_RAG/src/ingestion/chunker.py) triển khai thuật toán trượt cửa sổ dựa trên ranh giới ngữ pháp:
- **Chế độ token (mặc định khi có tokenizer embedding):** `CHUNK_SIZE_TOKENS=400`, `CHUNK_OVERLAP_TOKENS=50`. Giới hạn thực tế là `min(CHUNK_SIZE_TOKENS, max_seq_length - 64)` (xem [`get_chunk_token_limit`](../src/ingestion/tokenization.py)) để chunk và query luôn nằm trong context của model. Metadata ghi thêm `chunk_method` và `token_count`.
- **Chế độ ký tự (fallback):** `chunk_size` 1,200 ký tự, `chunk_overlap` 200 ký tự.
- **Bảo toàn số trang:** Mỗi chunk luôn gắn chặt với metadata `page_number`, `doc_name`, `chunk_index`, và cờ `is_scanned`.

---

### 3.4. Nạp đa nguồn tăng dần (Connectors, Sync Worker)

- **Mô hình**: `connectors` (nguồn đã khai báo, config không chứa bí mật), `connector_items` (mỗi item: `doc_name` = `<connector>__<key>`, `fingerprint` đã nạp thành công, `attempted_fingerprint`, trạng thái `active|deleted|failed|unsupported`), `sync_jobs` (hàng đợi: `queued → running → succeeded|partial|failed`, `counts`, `heartbeat_at`, `worker_id`). Unique index một phần đảm bảo mỗi connector có tối đa một job đang chờ/chạy.
- **Worker** (`python -m src.worker`, service `worker` trong compose): mỗi vòng `fail_stale` (job mất heartbeat > 5 phút), `enqueue_due` (theo `schedule_minutes`, đồng hồ DB), rồi claim một job bằng `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED LIMIT 1)`. Heartbeat 30 giây ở luồng nền; SIGTERM chạy nốt job hiện tại rồi dừng.
- **Thuật toán sync** (`SyncRunner`): liệt kê nguồn → item mới/đổi fingerprint được tải về với `previous_fingerprint` (web dùng conditional GET) → `ingest_connector_item` (cùng pipeline với upload: version, SHA-256, chunk, lineage, khoá advisory theo tài liệu). Item lỗi giữ `attempted_fingerprint` và không bị thử lại tự động cho tới khi nguồn đổi hoặc sync thủ công (`retry_failed`). Item vắng mặt bị xoá khỏi index; nếu nguồn trả rỗng mà trước đó có item, sync thất bại và không xoá gì (trừ `allow_empty`).
- **Đồng bộ chỉ mục giữa tiến trình**: commit phiên bản/xoá tài liệu phát `pg_notify('index_changed', doc_name)` trong cùng transaction; `IndexChangeListener` trong API nạp lại chunk của phiên bản active từ Qdrant vào BM25; mất kết nối thì rebuild toàn bộ.
- **Lineage**: job OpenLineage `sync_<connector>` (START/COMPLETE/FAIL, `outputStatistics.rowCount` = added + updated), mỗi `ingest_document` con mang `ParentRunFacet`.

## 4. Tầng lưu trữ & Cơ sở dữ liệu Vector (Storage & Vector Database)

### 4.1. Lưu trữ file gốc bền vững (`data/uploads/`)
- Mọi tài liệu tải lên được lưu trữ nguyên vẹn tại thư mục `data/uploads/`.
- **Cơ chế khử trùng lặp (Deduplication):** Trước khi nạp, hệ thống băm kiểm tra tên file đã chuẩn hóa NFC. Nếu file đã tồn tại, hệ thống bỏ qua việc phân tích lại để tiết kiệm chi phí tính toán.
- **Phục vụ file an toàn (In-browser File Serving):** Endpoint `/api/v1/files/{filename}` hỗ trợ xem tài liệu trực tiếp trên trình duyệt, có cơ chế ngăn chặn tấn công duyệt thư mục (*Path Traversal Prevention*) và mã hóa tiêu đề UTF-8 theo chuẩn RFC 5987 (`filename*=utf-8''...`).

### 4.2. Cơ sở dữ liệu Vector Qdrant
- **Collection Name:** `technical_documents`.
- **Khoảng cách tương đồng:** Cosine Similarity (`Distance.COSINE`).
- **Payload Schema:**
  ```json
  {
    "chunk_id": "3eaba124207a7dbd",
    "doc_name": "#19 - GraphRAG - Từ văn bản tới Knowledge Graph.pdf",
    "page_number": 4,
    "text": "1. GraphRAG là gì? Trong kỹ thuật RAG...",
    "metadata": {
      "chunk_index": 0,
      "is_scanned": false,
      "total_page_chunks": 5
    }
  }
  ```

---

## 5. Tầng truy xuất phức hợp (Hybrid Retrieval Engine)

Để đạt recall tối đa trong tài liệu kỹ thuật, hệ thống kết hợp Dense Vector Search và Sparse Keyword Search thông qua thuật toán **Reciprocal Rank Fusion (RRF)**:

```
                            [ Câu truy vấn (Query) ]
                                    |
                  +-----------------+-----------------+
                  |                                   |
                  v                                   v
        [ Dense Vector Search ]             [ Sparse BM25 Search ]
     (Semantic / Ý nghĩa ngữ cảnh)       (Technical IDs / TCVN / Mã số)
                  |                                   |
                  +-----------------+-----------------+
                                    |
                                    v
                     [ Reciprocal Rank Fusion (RRF) ]
                       RRF_Score = SUM( 1 / (60 + Rank) )
                                    |
                                    v
                       [ Top 20 Candidates Pool ]
                                    |
                                    v
                 [ Cross-Encoder Local Reranker ]
                  (BAAI/bge-reranker-v2-m3 Model)
                                    |
                                    v
                     [ Top 5 Reranked Context ]
```

### 5.1. Thuật toán Reciprocal Rank Fusion (RRF)
Công thức tính điểm dung hòa giữa Dense và Sparse:
$$RRF(d) = \sum_{m \in \{dense, sparse\}} \frac{1}{k + r_m(d)}$$
Trong đó $k = 60$, $r_m(d)$ là thứ hạng của tài liệu $d$ trong danh sách kết quả của phương pháp $m$.

### 5.2. Đột phá: BM25 không phân biệt dấu tiếng Việt (Accent-Agnostic BM25)
- **Vấn đề thực tế:** Tài liệu kỹ thuật quét scan cũ thường bị OCR nhận diện thành chữ không dấu (ví dụ `BOM CANH QUAY - THU NGHIEM`). Người dùng luôn gõ câu hỏi có dấu (`bơm cánh quay`). BM25 truyền thống cho điểm 0 vì không khớp chuỗi chính xác.
- **Giải pháp:** Trong [`BM25Retriever.tokenize`](file:///Users/lehieu/Projects/personal/Agentic_RAG/src/retrieval/bm25.py), hệ thống áp dụng kỹ thuật mở rộng song song: mỗi từ có dấu khi tokenize sẽ tự động sinh thêm phiên bản ASCII không dấu:
  ```python
  # Query: "bơm cánh quay"
  # Tokens sinh ra: ["bơm", "bom", "cánh", "canh", "quay"]
  ```
  Nhờ đó, câu hỏi có dấu tìm kiếm hoàn hảo trên tài liệu scan không dấu, đưa thứ hạng trang đích từ ngoài Top 50 lên thẳng **Vị trí #1**.

### 5.3. Xếp hạng lại cục bộ bảo toàn ứng viên hàng đầu (`CrossEncoderReranker`)
- Sử dụng mô hình Cross-Encoder `BAAI/bge-reranker-v2-m3`.
- **Cơ chế bảo vệ (Candidate Preservation Guard):** Khi văn bản OCR có nhiều ký tự lỗi, điểm xác suất của Cross-Encoder có thể bị suy giảm. Để ngăn Cross-Encoder vô tình đẩy các trang bằng chứng tốt nhất của Hybrid Search ra ngoài Top 5, hệ thống tự động kiểm tra và bảo toàn 2 ứng viên xuất sắc nhất của Hybrid Search vào ngữ cảnh gửi tới Generator.

---

## 6. Động cơ Agentic RAG (LangGraph State Machine)

Toàn bộ quy trình suy luận và kiểm định phản hồi được đóng gói trong một đồ thị trạng thái khép kín ([`AgentState`](file:///Users/lehieu/Projects/personal/Agentic_RAG/src/rag/state.py)) với **9 bước được đánh số**:

```mermaid
stateGraph-v2
    direction TD

    START --> 1_router
    
    1_router --> END: Nhận diện Chit-chat thuần túy
    1_router --> 2_expand_query: Câu hỏi nghiệp vụ kỹ thuật
    
    2_expand_query --> 3_hybrid_retrieve
    3_hybrid_retrieve --> 4_rerank
    4_rerank --> 5_grade_relevance
    
    5_grade_relevance --> 7_generate: Ngữ cảnh đủ thông tin (is_sufficient = True)
    5_grade_relevance --> 6_rewrite_query: Chưa đủ & còn lượt thử (retries < 1)
    5_grade_relevance --> 9_abstain: Chưa đủ & hết lượt thử
    
    6_rewrite_query --> 3_hybrid_retrieve
    
    7_generate --> 8_validate_citations
    
    8_validate_citations --> END: Trích dẫn hợp lệ & chuẩn xác
    8_validate_citations --> 7_generate: Sai trích dẫn & còn lượt sửa (gen_retries < 1)
    8_validate_citations --> 9_abstain: Sai trích dẫn & hết lượt thử
    
    9_abstain --> END: Từ chối dứt khoát (Chống ảo giác)
```

### Chi tiết các Node trong StateGraph:

| Node | Tên Node | Trách nhiệm xử lý |
| :--- | :--- | :--- |
| **Node 1** | `1_router` | Tách câu chào hỏi (Chit-chat) phản hồi tức thì mà không truy vấn DB. Tự động bóc tách tiền tố chào hỏi trong các câu hỏi hỗn hợp. |
| **Node 2** | `2_expand_query` | Sinh 3-4 biến thể truy vấn: thuật ngữ kỹ thuật quốc tế (ISO/IEC), từ khóa mở rộng, và dạng không dấu. |
| **Node 3** | `3_hybrid_retrieve` | Chạy truy vấn đa biến thể song song trên cả Dense Vector và BM25, hợp nhất qua RRF và khử trùng lặp. |
| **Node 4** | `4_rerank` | Xếp hạng lại bằng Cross-Encoder, áp dụng chốt chặn bảo toàn Top-2 kết quả Hybrid Search. |
| **Node 5** | `5_grade_relevance` | Đóng vai trò Giám khảo (Context Sufficiency Grader). Phân tích ngữ cảnh tìm được có chứa sự thật khách quan để trả lời không (chấp nhận lỗi chính tả OCR). |
| **Node 6** | `6_rewrite_query` | Vòng lặp phản chiếu (Reflection): Nhận phản hồi về khía cạnh còn thiếu từ Grader để viết lại truy vấn trúng đích hơn. |
| **Node 7** | `7_generate` | Tổng hợp câu trả lời dựa trên ngữ cảnh đã lọc, bắt buộc đính kèm trích dẫn `[Tài liệu: <tên>, Trang <số>]`. |
| **Node 8** | `8_validate_citations` | Kiểm tra hậu kiểm (Citation Grounding). Bắt buộc mọi trích dẫn phải tồn tại thực tế trong tập chunk đã truy xuất. Hỗ trợ trích dẫn đa trang (`Trang 1, 4`). |
| **Node 9** | `9_abstain` | Chốt chặn an toàn: Từ chối trả lời dứt khoát bằng câu: *"Tôi không tìm thấy thông tin này trong tài liệu được cung cấp."* khi không đủ dữ kiện, triệt tiêu ảo giác. |

---

## 7. Các giải pháp xử lý chuyên sâu & Tối ưu hóa (Technical Innovations)

### 7.1. Bộ bóc tách trích dẫn đa trang (`extract_raw_citations`)
Trong thực tế, mô hình ngôn ngữ lớn (LLM) thường trích dẫn tài liệu dưới nhiều hình thức linh hoạt:
- `[Tài liệu: doc.pdf, Trang 4]` (dạng chuẩn)
- `[Tài liệu: doc.pdf, Trang 1, 4]` (nhiều trang cách nhau dấu phẩy)
- `[Tài liệu: doc.pdf, Trang 1 và 5]` (nhiều trang dùng liên từ)
- `[doc.pdf, Trang 1-3]` (dải trang)
- `[doc.pdf (Trang 5)]` (dấu ngoặc đơn lồng)
- `[Trang 4]` (viết tắt số trang khi chỉ có 1 tài liệu trong ngữ cảnh)

Hàm [`extract_raw_citations`](file:///Users/lehieu/Projects/personal/Agentic_RAG/src/rag/generator.py) sử dụng kỹ thuật phân tách token regex hai giai đoạn (Two-phase bracket parsing):
```python
def extract_raw_citations(self, text: str) -> List[tuple]:
    extracted = []
    for bracket in self.BRACKET_PATTERN.findall(text):
        parts = re.split(r"(?:,\s*|\s*\|\s*|\s*-\s*|\s*\()?(?:các\s+)?(?:trang|page)(?:\s*:)?\s*", bracket, flags=re.IGNORECASE)
        if len(parts) >= 2:
            raw_doc = re.sub(r"^(?:tài\s+liệu|nguồn|file|tập\s+tin|doc)\s*:\s*", "", parts[0], flags=re.IGNORECASE).strip()
            raw_pages = parts[1].rstrip(")")
            page_numbers = set()
            for r in re.finditer(r"(\d+)\s*[-–—]\s*(\d+)", raw_pages):
                start, end = int(r.group(1)), int(r.group(2))
                for p in range(start, min(end + 1, start + 50)):
                    page_numbers.add(p)
            for num in re.findall(r"\b\d+\b", raw_pages):
                page_numbers.add(int(num))
            for p in sorted(page_numbers):
                extracted.append((raw_doc, p))
    return extracted
```
Giải pháp này triệt tiêu hoàn toàn lỗi hệ thống tự thu hồi câu trả lời đúng chỉ vì LLM trích dẫn nhiều trang cùng một lúc.

### 7.2. Khởi tạo nhanh chỉ mục BM25 từ Vector Store (Instant BM25 Hydration)
Thay vì phải đọc lại file từ đĩa và chạy lại OCR mỗi khi ứng dụng khởi động:
- Trong hàm `lifespan` của FastAPI, hệ thống sử dụng `client.scroll()` đọc toàn bộ payload từ Qdrant (thực hiện trong **<0.05 giây**).
- Chuyển đổi payload thành danh sách `DocumentChunk` và tái tạo cấu trúc `SafeBM25Okapi` ngay trên bộ nhớ RAM.

---

## 8. Tầng giao tiếp & API (FastAPI & gRPC Interfaces)

### 8.1. Đặc tả REST API (FastAPI)

#### `GET /api/v1/health`
Kiểm tra tình trạng sẵn sàng của hệ thống.
- **Response:**
  ```json
  {
    "status": "ok",
    "app_name": "Document Q&A Assistant",
    "retrieval_mode": "local",
    "vector_store": "cloud"
  }
  ```

#### `POST /api/v1/upload`
Nạp một hoặc nhiều tài liệu vào hệ thống.
- **Request:** `multipart/form-data` (trường `files` hoặc `file`), query param `mode`:
  - `mode=sync` (mặc định): xử lý xong mới trả về `200` với response bên dưới.
  - `mode=background`: chỉ kiểm tra định dạng/dedup và lưu file (nhanh), rồi trả
    **`202 Accepted`** kèm job để poll — OCR/chunking/indexing chạy nền:
    ```json
    {
      "job_id": "dadd90e12f7c463ea3716588c724601b",
      "filename": "tai_lieu.pdf",
      "status": "queued",
      "created_at": "2026-11-07T09:00:00+00:00"
    }
    ```
- **Response (sync):**
  ```json
  {
    "status": "success",
    "filename": "tài liệu máy bơm.pdf",
    "pages_extracted": 78,
    "pages_scanned_ocr": 78,
    "chunks_indexed": 151
  }
  ```

#### `GET /api/v1/upload/jobs/{job_id}`
Trạng thái của một job nạp tài liệu chạy nền: `queued → running → success | already_exists | failed`.
Khi kết thúc, `result` chứa `UploadResponse` đầy đủ (hoặc `error` nếu thất bại).

#### `GET /api/v1/files`
Liệt kê danh sách các tài liệu đã nạp kèm dung lượng.

#### `GET /api/v1/files/{filename}`
Xem trực tiếp tài liệu trên trình duyệt (Content-Type: `application/pdf`). Hỗ trợ mở trực tiếp đến trang thông qua thẻ neo URL `#page={n}`.

#### `POST /api/v1/query`
Thực hiện truy vấn câu hỏi qua quy trình Agentic RAG.
- **Request Body:**
  ```json
  {
    "question": "Thử nghiệm chấp nhận tính năng thủy lực của bơm cánh quay gồm những cấp nào?"
  }
  ```
  `top_k` (tùy chọn, nâng cao): số đoạn ngữ cảnh đưa vào LLM sau rerank. Bỏ trống để hệ thống dùng `RERANK_TOP_K` (mặc định 5; câu hỏi dài hơn 250 ký tự tự mở rộng lên 12).

#### `POST /api/v1/query/stream`
Cùng pipeline với `/query`, nhưng trả về **Server-Sent Events** để UI hiển thị tiến trình theo thời gian thực:
- **Media type:** `text/event-stream` (`Cache-Control: no-cache`, `X-Accel-Buffering: no` để tắt buffer của nginx).
- **Trình tự event:**
  | Event | Ý nghĩa |
  |---|---|
  | `session` | Phiên hội thoại đã được resolve/tạo (`{"session_id": "..."}`) |
  | `reasoning` | Một node LangGraph hoàn thành, gửi reasoning step mới (`{"step": "3. hybrid_retrieve: ..."}`) |
  | `answer` | `QAResponse` đầy đủ (answer, citations, abstained, reasoning_steps, session_id) |
  | `done` | Kết thúc turn; tin nhắn đã được persist vào SessionStore |
  | `error` | Lỗi pipeline (`{"detail": "Retrieval failure: ..."}`) |
- Event `answer` luôn có trước `done`; client nên fallback về `/query` khi endpoint này không khả dụng.
- **Response Body:**
  ```json
  {
    "answer": "Thử nghiệm chấp nhận tính năng thủy lực của bơm cánh quay gồm cấp 1 và cấp 2 [Tài liệu: tài liệu máy bơm.pdf, Trang 1].",
    "citations": [
      {
        "doc_name": "tài liệu máy bơm.pdf",
        "page_number": 1
      }
    ],
    "abstained": false,
    "retrieved_chunks": [...],
    "rewritten_queries": [...],
    "reasoning_steps": [
      "1. router: Đã chuẩn hóa câu hỏi...",
      "2. expand_query: Mở rộng truy vấn...",
      "3. hybrid_retrieve: Truy xuất được 20 đoạn ứng viên...",
      "4. rerank: Đã đánh giá và xếp hạng lại...",
      "5. grade_relevance: Ngữ cảnh đủ thông tin...",
      "7. generate: Tổng hợp câu trả lời...",
      "8. validate_citations: Hoàn thành kiểm tra trích dẫn (1 trích dẫn hợp lệ)"
    ]
  }
  ```

#### Connectors & sync jobs
| Endpoint | Mô tả |
|---|---|
| `POST /api/v1/connectors` | Tạo nguồn (`name` dạng `[a-z0-9-]`, `kind`, `config`, `schedule_minutes`); kiểm tra nguồn một lần, trả `item_count`. 409 nếu trùng tên, 422 nếu config sai/có trường lạ. |
| `GET /api/v1/connectors` | Danh sách kèm `last_job`. |
| `PATCH /api/v1/connectors/{id}` | Đổi `enabled`, `schedule_minutes`, tuỳ chọn không định danh; trường định danh → 422. |
| `DELETE /api/v1/connectors/{id}` | 202, xếp job `delete` gỡ toàn bộ tài liệu của nguồn. |
| `POST /api/v1/connectors/{id}/sync` | 202, xếp job sync thủ công (`retry_failed`); 409 khi đang có job hoặc nguồn bị tắt. |
| `GET /api/v1/connectors/{id}/jobs`, `GET /api/v1/sync-jobs/{id}` | Lịch sử và chi tiết job. |

#### Tìm kiếm không gọi LLM
| Endpoint | Mô tả |
|---|---|
| `POST /api/v1/search` | Body `{query (1..2000 ký tự), top_k (1..20, mặc định 5)}`. Hybrid (dense + BM25, RRF) rồi rerank như `/query`, không gọi LLM. Trả `{hits: [{doc_name, page_number, version, text, score}]}`; index rỗng → `hits: []`; reranker lỗi → giữ thứ tự hybrid. 503 khi retriever chưa sẵn sàng. |

#### MCP server (`src/mcp_server`)
- Service compose `mcp` chạy `python -m src.mcp_server`: `MCPServer` (SDK `mcp` 2.x) qua streamable HTTP tại `/mcp`, cổng `MCP_PORT` (8765), publish `127.0.0.1:8765` only.
- `ApiClient` (httpx) gọi `API_BASE_URL` (`http://api:8000`), gửi `X-API-Key` khi có `API_KEY`; timeout 120 s cho `ask`, 30 s cho phần còn lại. Lỗi HTTP/kết nối đổi thành thông báo ngắn ("API unreachable at …", "rate limited, retry later", …), trả về dưới dạng tool error, không lộ traceback.
- Tool đọc: `search_documents`, `ask`, `list_documents`, `get_document_versions`, `get_lineage`, `list_connectors`, `get_sync_job`. Tool ghi `sync_connector` chỉ đăng ký khi `MCP_ENABLE_WRITE_TOOLS=true`. Đầu ra dạng văn bản gọn; đoạn văn cắt ở 1.500 ký tự; `list_connectors` không trả `config`.
- Bảo vệ: chống DNS rebinding (chỉ chấp nhận Host `localhost`/`127.0.0.1`), `MCP_AUTH_TOKEN` tuỳ chọn bắt buộc `Authorization: Bearer <token>` (so sánh hằng thời gian).

### 8.2. Kiến trúc Microservice qua gRPC (`proto/retrieval.proto`)
Khi chuyển biến môi trường `RETRIEVAL_MODE=grpc`, module Retrieval được tách thành microservice độc lập chạy trên cổng `50051`:
- Hỗ trợ scale ngang độc lập tầng tính toán nhúng vector.
- Nếu gRPC service gặp sự cố, FastAPI Gateway trả về mã HTTP `503 Service Unavailable` rõ ràng thay vì lỗi không xác định.

---

## 9. Giao diện người dùng (React SPA Obsidian UI)

Giao diện người dùng hiện đại được xây dựng hoàn toàn bằng React SPA với kiến trúc Dark Theme tối giản (Obsidian / Slate theme) tại thư mục `frontend/`:
- **Phối màu & Thiết kế:** Nền than tối Obsidian `#0d1117`, panel trung tính `#161b22`, điểm nhấn công nghệ xanh Cyan/Blue sắc nét.
- **Không gian làm việc chia đôi (Split-Screen Workspace):** Tích hợp khung chat tương tác bên trái và trình xem tài liệu (Document Viewer) bên phải.
- **Trích dẫn thông minh một chạm (One-Click Citation Sync):** Nhấp vào bất kỳ badge trích dẫn hoặc bằng chứng nào sẽ tự động mở tài liệu và nhảy chính xác đến trang nguồn (`#page={page}`).
- **Quản lý phiên hội thoại & Lịch sử chat (Multi-turn Sessions):** Sidebar quản lý danh sách cuộc hội thoại, chuyển đổi nhanh giữa các phiên và lưu trữ lịch sử bền vững trên máy chủ (PostgreSQL).
- **Trực quan hóa Agentic RAG:** Các bước suy luận (Reasoning Steps), huy hiệu chuẩn hóa ngữ cảnh câu hỏi (`standalone_question`), và hộp bằng chứng đối sánh điểm số cosine.
- **Hỗ trợ công thức Toán học & Markdown:** Tích hợp KaTeX render trực tiếp biểu thức toán học và bảng đặc tả kỹ thuật.

---

## 10. Hướng dẫn cấu hình & Triển khai (Configuration & Deployment)

### 10.1. Yêu cầu hệ thống
- **Hệ điều hành:** macOS / Linux / Windows WSL2.
- **Python:** Phiên bản 3.10, 3.11 hoặc 3.12.
- **Node.js:** Phiên bản 18 trở lên và npm.
- **Tesseract OCR (Tùy chọn cho OCR fallback):** `brew install tesseract tesseract-lang` (macOS) hoặc `apt-get install tesseract-ocr tesseract-ocr-vie` (Ubuntu).

### 10.2. Thiết lập biến môi trường (`.env`)
Tạo file `.env` ở thư mục gốc của dự án:
```bash
# LLM Provider: "gemini" hoặc "openai"
LLM_PROVIDER=gemini
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_MODEL=gemini-3.5-flash-lite

# Qdrant Vector Database
QDRANT_PATH=data/qdrant_storage
QDRANT_COLLECTION=technical_documents
# Nếu dùng Qdrant Cloud (bỏ trống nếu dùng cục bộ):
QDRANT_URL=https://your-cluster.qdrant.io
QDRANT_API_KEY=your_qdrant_api_key

# Embedding & Reranker (đổi model/chiều vector => chạy scripts/reindex.py)
EMBEDDING_MODEL=intfloat/multilingual-e5-large-instruct
EMBEDDING_MAX_SEQ_LENGTH=512
EMBEDDING_BATCH_SIZE=32
EMBEDDING_DEVICE=            # "mps" / "cuda" / để trống = auto
RERANKER_MODEL=BAAI/bge-reranker-v2-m3
CHUNK_SIZE_TOKENS=400
CHUNK_OVERLAP_TOKENS=50

# Chế độ Retrieval: "local" hoặc "grpc"
RETRIEVAL_MODE=local
```

### 10.3. Lệnh vận hành hệ thống

#### Cài đặt thư viện:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

#### Khởi động FastAPI Backend Server:
```bash
.venv/bin/uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --reload
```

#### Khởi động React SPA Frontend:
```bash
cd frontend
npm install
npm run dev
```
Truy cập giao diện tại: [http://localhost:5173](http://localhost:5173)

#### Khởi động gRPC Server (Khi chạy ở chế độ microservice):
```bash
.venv/bin/python src/retrieval/grpc_server.py --port 50051
```

---

## 11. Chiến lược kiểm thử & Đảm bảo chất lượng (Testing & QA)

Dự án áp dụng phương pháp kiểm thử toàn diện với **111 bài test tự động** (100% Passed) được tổ chức theo từng tầng logic:

```
tests/
├── test_agentic_rag.py         # Kiểm thử 9 nodes LangGraph, routing, grader, correction
├── test_api.py                 # Kiểm thử endpoints REST, tải file, upload, mã lỗi 400/501/503
├── test_bm25.py                # Kiểm thử tokenizer kỹ thuật, accent-agnostic, indexing
├── test_chunker.py             # Kiểm thử chia đoạn bảo toàn câu và metadata số trang
├── test_document_extractor.py  # Kiểm thử trích xuất TXT, DOCX, ảnh OCR, mã lỗi định dạng
├── test_e2e.py                 # Kiểm thử tích hợp toàn diện luồng Ingestion -> Q&A
├── test_eval.py                # Kiểm thử định lượng Recall@K và tỷ lệ từ chối ảo giác
├── test_file_storage.py        # Kiểm thử khử trùng lặp file, path traversal, RFC 5987
├── test_grpc.py                # Kiểm thử microservice gRPC protobuf communication
├── test_hybrid.py              # Kiểm thử thuật toán hợp nhất điểm số RRF
├── test_models.py              # Kiểm thử Pydantic validation schemas
├── test_ocr_engine.py          # Kiểm thử nhận dạng ký tự quang học OCR
├── test_pdf_extractor.py       # Kiểm thử trích xuất PyMuPDF và dung sai lỗi từng trang
├── test_rag.py                 # Kiểm thử prompt synthesis, citation parsing, abstention
├── test_reranker.py            # Kiểm thử khởi tạo lười (lazy load) và ranking BAAI reranker
├── test_retrieval.py           # Kiểm thử giao diện LocalRetriever
├── test_session_api.py         # Kiểm thử REST API quản lý session và lịch sử hội thoại
├── test_session_store.py       # Kiểm thử PostgreSQL SessionStore, cascade deletion, sliding window
├── test_contextualizer.py      # Kiểm thử Node contextualize query chuẩn hoá câu hỏi đa lượt
└── test_vector_store.py        # Kiểm thử tích hợp Qdrant Cloud / In-memory
```

### Chạy kiểm thử tự động:
```bash
# Chạy toàn bộ bài test Backend (Pytest)
.venv/bin/pytest -v

# Chạy toàn bộ bài test Frontend (Vitest)
cd frontend && npm run test -- --run
```

---

## 12. Tổng kết

Kiến trúc **Agentic RAG v2** trong dự án đã giải quyết toàn diện các rào cản kỹ thuật của việc hỏi đáp trên tài liệu kỹ thuật phức tạp:
1. **Chính xác tuyệt đối:** Loại bỏ triệt để ảo giác thông qua vòng lặp kiểm định trích dẫn và cơ chế từ chối có chủ đích.
2. **Khả năng thích ứng cao:** Tự sửa đổi truy vấn khi tài liệu bị thiếu thông tin hoặc khi văn bản quét OCR bị mờ/mất dấu.
3. **Trải nghiệm trực quan:** Người dùng kiểm tra được số trang và mở ngay trang tài liệu gốc chỉ với 1 click chuột.
4. **Kiến trúc bền vững:** Modular monolith chia lớp rõ ràng (API → Application → Domain), chạy thành các process `api`, `worker`, `mcp` dùng chung PostgreSQL; tầng Retrieval đi qua interface `BaseRetriever` nên tách ra server gRPC được mà không sửa agent.


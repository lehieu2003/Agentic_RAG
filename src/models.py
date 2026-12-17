"""Pydantic data models for Document Q&A Assistant."""

from enum import Enum
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID
from pydantic import BaseModel, Field


class IngestionQuality(BaseModel):
    """Data-quality metrics computed for one ingested document version."""

    pages_total: int = 0
    pages_scanned_ocr: int = 0
    ocr_ratio: float = 0.0
    empty_pages: int = 0
    empty_page_ratio: float = 0.0
    chunks_total: int = 0
    chunks_per_page: float = 0.0
    duplicate_chunks: int = 0
    duplicate_chunk_ratio: float = 0.0
    short_chunks: int = 0
    avg_chunk_chars: float = 0.0
    avg_chunk_tokens: Optional[float] = None
    warnings: List[str] = Field(default_factory=list)


class DocumentVersion(BaseModel):
    """One registered version of a document (see ``DocumentRegistry``)."""

    doc_name: str
    version: int
    sha256: str
    size_bytes: int
    status: str
    pages: int
    chunks: int
    quality: IngestionQuality
    created_at: str
    id: Optional[int] = None
    source_uri: Optional[str] = None
    ingestion_run_id: Optional[str] = None


class RegistrySummary(BaseModel):
    """Aggregate ingestion health across all active documents."""

    active_documents: int
    superseded_versions: int
    deleted_versions: int
    total_chunks: int
    total_pages: int
    avg_ocr_ratio: float
    avg_duplicate_chunk_ratio: float
    documents_with_warnings: List[str] = Field(default_factory=list)


class UploadResponse(BaseModel):
    """Response returned upon document upload and indexing.

    ``status`` is one of ``success`` (new document), ``updated`` (same filename,
    new content -> new version) or ``already_exists`` (identical content already
    indexed, see ``duplicate_of``).
    """

    filename: str
    pages_extracted: int
    pages_digital: int
    pages_scanned_ocr: int
    chunks_indexed: int
    status: str = "success"
    message: Optional[str] = None
    sha256: Optional[str] = None
    version: Optional[int] = None
    duplicate_of: Optional[str] = None
    quality: Optional[IngestionQuality] = None


class IngestionJobStatus(str, Enum):
    """Lifecycle of a background ingestion job."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCESS = "success"
    ALREADY_EXISTS = "already_exists"
    FAILED = "failed"


class IngestionJobResponse(BaseModel):
    """Status of one background ingestion job (polled by the client)."""

    job_id: str
    filename: str
    status: IngestionJobStatus
    created_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    result: Optional[UploadResponse] = None
    error: Optional[str] = None


class FileSummary(BaseModel):
    """Summary metadata of an uploaded file stored on disk."""

    filename: str
    size_bytes: int
    uploaded_at: str
    file_type: str
    connector: Optional[str] = None  # set when a connector manages the document


class DocumentChunk(BaseModel):
    """Represents a chunk of text extracted from a specific document and page."""

    chunk_id: str
    doc_name: str
    page_number: int = Field(..., ge=1, description="1-indexed page number")
    text: str
    metadata: Dict[str, Any] = Field(default_factory=dict)


class RetrievalResult(BaseModel):
    """Result returned from vector similarity search."""

    chunk: DocumentChunk
    score: float = Field(..., description="Similarity score (e.g. Cosine distance/similarity)")


class Citation(BaseModel):
    """Citation referencing a specific document and page."""

    doc_name: str
    page_number: int = Field(..., ge=1)


class SearchRequest(BaseModel):
    """Retrieval-only search request."""

    query: str = Field(..., min_length=1, max_length=2000, description="Câu truy vấn")
    top_k: int = Field(default=5, ge=1, le=20, description="Số đoạn trả về sau rerank")


class SearchHit(BaseModel):
    """One ranked passage."""

    doc_name: str
    page_number: int
    version: Optional[int] = None
    text: str
    score: float


class SearchResponse(BaseModel):
    hits: List[SearchHit] = Field(default_factory=list)


class QARequest(BaseModel):
    """Incoming user question request."""

    question: str = Field(
        ...,
        description="Câu hỏi bằng ngôn ngữ tự nhiên về tài liệu kỹ thuật",
        examples=["Nhiệt độ tối đa cho phép của thân bơm là bao nhiêu độ?"]
    )
    top_k: Optional[int] = Field(
        default=None,
        ge=1,
        le=20,
        description=(
            "(Nâng cao) Số đoạn ngữ cảnh đưa vào LLM sau rerank. Bỏ trống để hệ thống tự chọn "
            "(RERANK_TOP_K; câu hỏi dài sẽ tự mở rộng lên COMPLEX_QUERY_TOP_K)."
        ),
        examples=[None]
    )
    session_id: Optional[str] = Field(
        default=None,
        description="ID phiên hội thoại cho ngữ cảnh đa lượt (multi-turn conversation)",
        examples=["550e8400-e29b-41d4-a716-446655440000"]
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "question": "Nhiệt độ tối đa cho phép của thân bơm là bao nhiêu độ?",
                    "session_id": "550e8400-e29b-41d4-a716-446655440000"
                }
            ]
        }
    }


class QAResponse(BaseModel):
    """Response returned by the Document Q&A Assistant."""

    answer: str
    citations: List[Citation] = Field(default_factory=list)
    abstained: bool = False
    retrieved_chunks: List[RetrievalResult] = Field(default_factory=list)
    rewritten_queries: Optional[List[str]] = None
    reasoning_steps: Optional[List[str]] = None
    standalone_question: Optional[str] = None
    session_id: Optional[str] = None
    message_id: Optional[str] = Field(
        default=None, description="Id of the persisted answer; use it with /messages/{id}/lineage."
    )


class AnswerRetrieval(BaseModel):
    """One chunk an answer was built from (lineage record)."""

    rank: int
    chunk_id: str
    doc_name: str
    doc_version: Optional[int] = None
    page_number: int
    score: Optional[float] = None
    cited: bool


class LineageChunk(BaseModel):
    """A chunk an answer used, traced to its document version and source."""

    rank: int
    score: Optional[float] = None
    cited: bool
    chunk_id: str
    page_number: int
    text: Optional[str] = None
    doc_name: str
    doc_version: Optional[int] = None
    sha256: Optional[str] = None
    quality: Optional[IngestionQuality] = None
    ingested_at: Optional[str] = None
    ingestion_run_id: Optional[str] = None
    source_type: Optional[str] = None
    source_uri: Optional[str] = None
    original_name: Optional[str] = None
    # Set when a connector sync ingested this version (None for uploads).
    sync_job_id: Optional[str] = None
    connector: Optional[str] = None


class MessageLineage(BaseModel):
    """Lineage of one answer: answer -> chunks -> document versions -> sources."""

    message_id: str
    session_id: str
    created_at: str
    answer: str
    lineage_available: bool = Field(
        ..., description="False for answers stored before lineage was recorded."
    )
    chunks: List[LineageChunk] = Field(default_factory=list)


class VersionUsage(BaseModel):
    """One answer that used a given document version."""

    message_id: str
    session_id: str
    created_at: str
    question: Optional[str] = None
    chunks_used: int
    cited: bool


class VersionUsagesResponse(BaseModel):
    """Answers that used one document version (impact analysis)."""

    doc_name: str
    version: int
    total: int
    items: List[VersionUsage] = Field(default_factory=list)


class SessionSummary(BaseModel):
    """Summary of a chat session."""

    id: str
    title: str
    created_at: str
    updated_at: str


class SessionListResponse(BaseModel):
    """List of all chat session summaries."""

    sessions: List[SessionSummary]


class ChatMessage(BaseModel):
    """Represents a single message in a conversation session."""

    role: str
    content: str
    citations: Optional[List[Citation]] = None
    reasoning_steps: Optional[List[str]] = None
    created_at: Optional[str] = None
    id: Optional[str] = None
    standalone_question: Optional[str] = None

    model_config = {"extra": "ignore"}


class SessionDetailResponse(BaseModel):
    """Detailed chat session including history messages."""

    session: SessionSummary
    messages: List[ChatMessage]


class BatchDeleteSessionsRequest(BaseModel):
    """Request payload to delete multiple chat sessions."""

    session_ids: List[str] = Field(default_factory=list, description="Danh sách ID các phiên cần xoá")



# --------------------------------------------------------------------------- #
# Connectors (multi-source incremental ingestion)
# --------------------------------------------------------------------------- #
ConnectorKind = Literal["folder", "s3", "web"]
ItemStatus = Literal["active", "deleted", "failed", "unsupported"]
JobStatus = Literal["queued", "running", "succeeded", "partial", "failed"]


class Connector(BaseModel):
    """A configured document source (config never holds secrets)."""

    id: int
    name: str
    kind: ConnectorKind
    config: Dict[str, Any]
    schedule_minutes: Optional[int] = None
    enabled: bool = True
    created_at: str
    last_synced_at: Optional[str] = None


class ConnectorItem(BaseModel):
    """What the last sync knew about one item of a connector."""

    connector_id: int
    item_key: str
    doc_name: str
    fingerprint: Optional[str] = None
    attempted_fingerprint: Optional[str] = None
    sha256: Optional[str] = None
    status: ItemStatus
    last_error: Optional[str] = None


class SyncJob(BaseModel):
    """One queued/running/finished sync (or delete) of a connector."""

    id: UUID
    connector_id: int
    kind: Literal["sync", "delete"]
    trigger: Literal["schedule", "manual"]
    retry_failed: bool = False
    status: JobStatus
    counts: Dict[str, int] = Field(default_factory=dict)
    error: Optional[str] = None
    worker_id: Optional[str] = None
    queued_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    heartbeat_at: Optional[str] = None


class ConnectorCreate(BaseModel):
    name: str
    kind: ConnectorKind
    config: Dict[str, Any] = Field(default_factory=dict)
    schedule_minutes: Optional[int] = Field(default=None, gt=0)
    enabled: bool = True


class ConnectorUpdate(BaseModel):
    """Only fields present in the request body are changed (``schedule_minutes: null`` = manual only)."""

    enabled: Optional[bool] = None
    schedule_minutes: Optional[int] = Field(default=None, gt=0)
    config: Optional[Dict[str, Any]] = None


class ConnectorOut(Connector):
    last_job: Optional[SyncJob] = None
    item_count: Optional[int] = None


class SyncJobList(BaseModel):
    items: List[SyncJob]
    total: int

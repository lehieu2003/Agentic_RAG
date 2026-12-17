"""Configuration management using Pydantic Settings."""

from typing import Literal
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env file."""

    app_name: str = "Document Q&A Assistant"
    upload_dir: str = "data/uploads"
    # Root that folder connectors resolve their relative `path` against.
    sources_root: str = "data/sources"
    # Web connectors refuse private, loopback and link-local addresses (SSRF guard);
    # set WEB_ALLOW_PRIVATE_HOSTS=true only to crawl an intranet site you trust.
    web_allow_private_hosts: bool = False
    # PostgreSQL: sessions, document registry and lineage. Schema via Alembic.
    database_url: str = "postgresql://rag:rag@localhost:5432/rag"
    # OpenLineage endpoint (e.g. Marquez at http://localhost:5000); empty = disabled.
    openlineage_url: str = ""
    openlineage_namespace: str = "agentic-rag"
    qdrant_path: str = "data/qdrant_storage"
    qdrant_collection: str = "technical_documents"
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    embedding_model: str = "intfloat/multilingual-e5-large-instruct"
    embedding_device: str = ""
    embedding_max_seq_length: int = 512
    embedding_batch_size: int = 32
    llm_provider: Literal["gemini", "openai", "mock"] = "gemini"
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: str = ""
    openai_api_key: str = ""
    grpc_port: int = 50051
    grpc_host: str = "localhost"
    retrieval_mode: Literal["local", "grpc"] = "local"
    min_relevance_score: float = 0.35
    reranker_model: str = "BAAI/bge-reranker-v2-m3"
    # 'cpu' | 'mps' | 'cuda' — empty lets sentence-transformers auto-pick
    # (MPS on Apple Silicon, CPU in containers).
    reranker_device: str = ""
    # (query, passage) pairs scored per cross-encoder predict call.
    rerank_batch_size: int = 8
    # Early exit: stop scoring lower-ranked candidates once top_k chunks reach
    # this relevance probability (0–1; the cross-encoder output goes through
    # Sigmoid). Set above 1 (e.g. 1.1) to disable early exit entirely.
    rerank_early_exit_score: float = 0.5
    hybrid_rrf_k: int = 60
    hybrid_candidate_top_k: int = 20
    rerank_top_k: int = 5
    chunk_size: int = 1200
    chunk_overlap: int = 200
    chunk_size_tokens: int = 400
    chunk_overlap_tokens: int = 50
    max_retries: int = 1
    max_gen_retries: int = 1
    candidate_pool_size: int = 25
    top_preservation_k: int = 2
    complex_query_threshold: int = 250
    complex_query_top_k: int = 12
    max_citation_page_range: int = 50

    # Security: everything below is opt-in so local development stays open.
    # Comma-separated origins for CORS; "*" keeps the current allow-all behavior.
    cors_allow_origins: str = "*"
    # When set, /api/v1 business routes require the X-API-Key header
    # (or an "Authorization: Bearer <key>" header) matching this value.
    api_key: str = ""

    # MCP server (src/mcp_server): talks to the API over HTTP.
    api_base_url: str = "http://api:8000"
    mcp_enable_write_tools: bool = False
    mcp_auth_token: str = ""
    mcp_port: int = 8765
    # Per-file upload cap in megabytes; 0 disables the limit.
    max_upload_mb: float = 50
    # Requests per minute per client IP on /api/v1 (0 = disabled).
    rate_limit_rpm: int = 0

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()


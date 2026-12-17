"""Retrieval-only search route (no LLM): ranked passages with document, page and version."""

from typing import Annotated

from fastapi import APIRouter, Depends

from src.api.dependencies import get_search_service
from src.application.search_service import SearchService
from src.models import SearchRequest, SearchResponse

router = APIRouter()


@router.post(
    "/search",
    response_model=SearchResponse,
    tags=["Hỏi đáp tài liệu (Q&A)"],
    summary="Tìm đoạn tài liệu liên quan (không gọi LLM)",
)
def search_documents(
    body: SearchRequest,
    service: Annotated[SearchService, Depends(get_search_service)],
) -> SearchResponse:
    """Hybrid retrieval (dense + BM25) then rerank; returns the top passages."""
    return SearchResponse(hits=service.search(body.query, body.top_k))

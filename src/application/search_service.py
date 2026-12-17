"""Retrieval-only search: hybrid candidates, cross-encoder rerank, no LLM call."""

import logging
from typing import Any, List, Optional

from src.models import RetrievalResult, SearchHit

logger = logging.getLogger(__name__)


class SearchService:
    """Rank indexed passages for a query the same way the RAG agent does before generation."""

    def __init__(self, retriever: Any, reranker: Optional[Any], candidate_pool_size: int) -> None:
        self._retriever = retriever
        self._reranker = reranker
        self._pool = candidate_pool_size

    def search(self, query: str, top_k: int) -> List[SearchHit]:
        if self._retriever is None:
            return []
        candidates: List[RetrievalResult] = self._retriever.search(query, top_k=max(top_k * 4, self._pool)) or []
        if not candidates:
            return []
        ranked = candidates[:top_k]
        if self._reranker is not None:
            try:
                ranked = self._reranker.rerank(query, candidates, top_k=top_k)
            except Exception:
                logger.warning("Reranker failed for /search; using hybrid order", exc_info=True)
                ranked = candidates[:top_k]
        return [
            SearchHit(
                doc_name=r.chunk.doc_name,
                page_number=r.chunk.page_number,
                version=r.chunk.metadata.get("doc_version"),
                text=r.chunk.text,
                score=float(r.score),
            )
            for r in ranked
        ]

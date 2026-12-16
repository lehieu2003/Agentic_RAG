"""Cross-Encoder reranker module with lazy model initialization."""

import logging
import time
from typing import Any, List, Optional
import numpy as np

from src.models import RetrievalResult

logger = logging.getLogger(__name__)

# Module-level placeholder so monkeypatching or patch can target this symbol
CrossEncoder: Any = None


class CrossEncoderReranker:
    """Reranks retrieved candidate chunks using a local CrossEncoder model.

    Candidates arrive ordered by RRF rank, so they are scored in small
    batches in that order; once ``top_k`` chunks already reach
    ``early_exit_score`` the remaining (lower-ranked) candidates are skipped.
    """

    def __init__(
        self,
        model_name: str = "BAAI/bge-reranker-base",
        device: Optional[str] = None,
        batch_size: int = 8,
        early_exit_score: Optional[float] = 0.5,
    ) -> None:
        """Initialize CrossEncoderReranker with model specifications.

        Args:
            model_name: HuggingFace model identifier for the cross-encoder.
            device: Computing device ('cpu', 'cuda', 'mps', or None for auto).
            batch_size: Number of (query, passage) pairs scored per predict call.
            early_exit_score: Relevance probability (0–1; sentence-transformers
                applies Sigmoid to single-label cross-encoders) above which a
                chunk counts as clearly relevant; reranking stops once
                ``top_k`` chunks reach it. ``None`` or a value above 1
                disables early exit.
        """
        self.model_name = model_name
        self.device = device
        self.batch_size = max(1, int(batch_size))
        self.early_exit_score = early_exit_score
        self._model = None

    def _get_model(self):
        """Lazily initialize and return the CrossEncoder instance."""
        if self._model is None:
            ce_cls = globals().get("CrossEncoder")
            if ce_cls is None:
                from sentence_transformers import CrossEncoder as ce_cls
            self._model = ce_cls(self.model_name, device=self.device)
            logger.info(
                "CrossEncoder '%s' loaded on device=%s",
                self.model_name,
                getattr(self._model, "device", self.device),
            )
        return self._model

    def rerank(
        self,
        query: str,
        candidates: List[RetrievalResult],
        top_k: int = 5,
    ) -> List[RetrievalResult]:
        """Rerank candidates based on cross-encoder similarity with query.

        Args:
            query: User's question.
            candidates: List of candidate RetrievalResult instances (RRF order).
            top_k: Maximum number of reranked candidates to return.

        Returns:
            List of RetrievalResult instances sorted descending by cross-encoder score.
        """
        if not candidates or top_k <= 0:
            return []

        if not query or not isinstance(query, str) or not query.strip():
            return []

        model = self._get_model()
        pairs = [(query, candidate.chunk.text) for candidate in candidates]

        start = time.perf_counter()
        scored: List[tuple[int, float]] = []
        for batch_start in range(0, len(pairs), self.batch_size):
            batch_pairs = pairs[batch_start:batch_start + self.batch_size]
            raw_scores = model.predict(batch_pairs, batch_size=len(batch_pairs))

            if isinstance(raw_scores, (int, float, np.floating)):
                batch_scores = [float(raw_scores)]
            elif hasattr(raw_scores, "__iter__"):
                batch_scores = [float(s) for s in raw_scores]
            else:
                batch_scores = [float(raw_scores)]
            scored.extend(zip(range(batch_start, batch_start + len(batch_pairs)), batch_scores))

            confident = 0
            if self.early_exit_score is not None:
                confident = sum(1 for _, s in scored if s >= self.early_exit_score)
                if confident >= top_k:
                    logger.info(
                        "rerank early-exit: %d/%d candidates scored, %d already >= %.2f",
                        len(scored), len(pairs), confident, self.early_exit_score,
                    )
                    break

        reranked = [
            RetrievalResult(chunk=candidates[i].chunk, score=s)
            for i, s in scored
        ]
        reranked.sort(key=lambda r: r.score, reverse=True)
        logger.info(
            "rerank scored %d/%d candidates on %s in %.2fs",
            len(scored), len(pairs), getattr(model, "device", self.device), time.perf_counter() - start,
        )
        return reranked[:top_k]

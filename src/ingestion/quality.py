"""Data-quality checks computed for every ingested document.

The checks are pure functions over the extracted pages and produced chunks so
they can be unit-tested without any model, OCR engine, or vector store.
Thresholds are module constants to keep the rules visible and tweakable.
"""

import hashlib
import re
from typing import Any, Dict, List

from src.models import DocumentChunk, IngestionQuality

# A page counts as "empty" when extraction produced no non-whitespace text.
# Warning thresholds (ratios in [0, 1]):
EMPTY_PAGE_RATIO_WARN = 0.30
OCR_RATIO_WARN = 0.50
DUPLICATE_CHUNK_RATIO_WARN = 0.10
SHORT_CHUNK_RATIO_WARN = 0.30
SHORT_CHUNK_CHARS = 50

_WS = re.compile(r"\s+")


def _text_fingerprint(text: str) -> str:
    """Whitespace/case-insensitive fingerprint used for duplicate detection."""
    return hashlib.sha1(_WS.sub(" ", text).strip().lower().encode("utf-8")).hexdigest()


def _ratio(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 0.0


def compute_quality(pages: List[Dict[str, Any]], chunks: List[DocumentChunk]) -> IngestionQuality:
    """Compute completeness / duplicate / OCR metrics and human-readable warnings."""
    pages_total = len(pages)
    scanned = sum(1 for p in pages if p.get("is_scanned"))
    empty_pages = sum(1 for p in pages if not (p.get("text") or "").strip())

    chunks_total = len(chunks)
    fingerprints = [_text_fingerprint(c.text) for c in chunks]
    duplicate_chunks = chunks_total - len(set(fingerprints))
    lengths = [len(c.text) for c in chunks]
    short_chunks = sum(1 for n in lengths if n < SHORT_CHUNK_CHARS)
    token_counts = [
        c.metadata["token_count"] for c in chunks if isinstance(c.metadata.get("token_count"), int)
    ]

    quality = IngestionQuality(
        pages_total=pages_total,
        pages_scanned_ocr=scanned,
        ocr_ratio=_ratio(scanned, pages_total),
        empty_pages=empty_pages,
        empty_page_ratio=_ratio(empty_pages, pages_total),
        chunks_total=chunks_total,
        chunks_per_page=round(chunks_total / pages_total, 2) if pages_total else 0.0,
        duplicate_chunks=duplicate_chunks,
        duplicate_chunk_ratio=_ratio(duplicate_chunks, chunks_total),
        short_chunks=short_chunks,
        avg_chunk_chars=round(sum(lengths) / chunks_total, 1) if chunks_total else 0.0,
        avg_chunk_tokens=round(sum(token_counts) / len(token_counts), 1) if token_counts else None,
    )

    warnings: List[str] = []
    if chunks_total == 0:
        warnings.append("no_chunks: nothing was indexed for this document")
    if quality.empty_page_ratio > EMPTY_PAGE_RATIO_WARN:
        warnings.append(
            f"empty_pages: {empty_pages}/{pages_total} pages produced no text (completeness risk)"
        )
    if quality.ocr_ratio > OCR_RATIO_WARN:
        warnings.append(
            f"high_ocr_ratio: {scanned}/{pages_total} pages needed OCR (accuracy risk)"
        )
    if quality.duplicate_chunk_ratio > DUPLICATE_CHUNK_RATIO_WARN:
        warnings.append(
            f"duplicate_chunks: {duplicate_chunks}/{chunks_total} chunks repeat earlier text"
        )
    if chunks_total and _ratio(short_chunks, chunks_total) > SHORT_CHUNK_RATIO_WARN:
        warnings.append(
            f"short_chunks: {short_chunks}/{chunks_total} chunks under {SHORT_CHUNK_CHARS} chars"
        )
    quality.warnings = warnings
    return quality

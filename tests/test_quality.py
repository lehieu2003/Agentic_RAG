"""Unit tests for the pure ingestion data-quality checks."""

from src.ingestion.quality import compute_quality
from src.models import DocumentChunk


def _chunk(i, text, tokens=None):
    meta = {"token_count": tokens} if tokens is not None else {}
    return DocumentChunk(chunk_id=str(i), doc_name="d.pdf", page_number=1, text=text, metadata=meta)


def test_clean_document_has_no_warnings():
    pages = [{"text": "x" * 200, "is_scanned": False}] * 2
    chunks = [_chunk(1, "a" * 120 + " one", 30), _chunk(2, "b" * 120 + " two", 50)]
    q = compute_quality(pages, chunks)
    assert q.warnings == []
    assert q.chunks_per_page == 1.0
    assert q.avg_chunk_tokens == 40.0


def test_flags_empty_pages_ocr_and_duplicates():
    pages = [
        {"text": "", "is_scanned": True},
        {"text": "   ", "is_scanned": True},
        {"text": "real text " * 20, "is_scanned": False},
    ]
    dup = "Repeated header text that appears on every page of the file."
    chunks = [_chunk(1, dup), _chunk(2, dup.upper()), _chunk(3, "  " + dup + "  ")]
    q = compute_quality(pages, chunks)
    assert q.empty_pages == 2 and q.pages_scanned_ocr == 2
    assert q.duplicate_chunks == 2
    kinds = {w.split(":")[0] for w in q.warnings}
    assert {"empty_pages", "high_ocr_ratio", "duplicate_chunks"} <= kinds


def test_no_chunks_warns_and_never_divides_by_zero():
    q = compute_quality([], [])
    assert q.chunks_total == 0 and q.chunks_per_page == 0.0
    assert q.warnings[0].startswith("no_chunks")

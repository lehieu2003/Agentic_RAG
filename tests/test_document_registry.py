"""PostgreSQL document version registry."""

from datetime import datetime, timedelta

from src.models import IngestionQuality
from src.storage.document_registry import DocumentRegistry


def _add(reg, version, sha="s", quality=None):
    return reg.add_version(
        doc_name="a.pdf", version=version, sha256=sha, size_bytes=10,
        pages=1, chunks=2, quality=quality or IngestionQuality(),
    )


def test_add_version_supersedes_previous(db_pool):
    reg = DocumentRegistry(db_pool)
    _add(reg, 1, "s1")
    _add(reg, 2, "s2")
    assert [v.status for v in reg.history("a.pdf")] == ["superseded", "active"]
    assert reg.latest_active("a.pdf").version == 2
    assert reg.next_version("a.pdf") == 3


def test_created_at_is_isoformat_utc(db_pool):
    reg = DocumentRegistry(db_pool)
    _add(reg, 1)
    created = reg.history("a.pdf")[0].created_at
    assert datetime.fromisoformat(created).utcoffset() == timedelta(0)


def test_quality_roundtrip(db_pool):
    reg = DocumentRegistry(db_pool)
    q = IngestionQuality(warnings=["x"], ocr_ratio=0.5)
    _add(reg, 1, quality=q)
    assert reg.history("a.pdf")[0].quality == q
    assert reg.find_active_by_hash("s").doc_name == "a.pdf"

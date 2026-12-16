"""Immutable, content-addressed copies of every ingested file."""

from src.storage.file_archive import FileArchive


def test_archive_store_twice_same_sha(tmp_path):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"pdf-bytes")
    archive = FileArchive(tmp_path / "uploads")
    p1 = archive.store(src, "abc", ".pdf")
    p2 = archive.store(src, "abc", ".pdf")
    assert p1 == p2 == tmp_path / "uploads" / ".versions" / "abc.pdf"
    assert p1.read_bytes() == b"pdf-bytes"
    assert len(list((tmp_path / "uploads" / ".versions").iterdir())) == 1


def test_path_for(tmp_path):
    assert FileArchive(tmp_path).path_for("ff", ".txt") == tmp_path / ".versions" / "ff.txt"

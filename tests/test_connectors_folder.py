"""Connector naming rules and the folder connector."""

import os
import time
import unicodedata

import pytest

from src.config import settings
from src.connectors.base import doc_name_for, validate_name
from src.connectors.folder import FolderConnector
from src.connectors.registry import IDENTITY_FIELDS, build_connector
from src.models import Connector


def test_doc_name_for():
    assert doc_name_for("docs", "a/b/c.pdf") == "docs__a__b__c.pdf"
    nfd = unicodedata.normalize("NFD", "tài liệu.pdf")
    assert doc_name_for("docs", nfd) == unicodedata.normalize("NFC", "docs__tài liệu.pdf")
    with pytest.raises(ValueError):
        doc_name_for("docs", "../secret.pdf")
    with pytest.raises(ValueError):
        doc_name_for("docs", "a/\x00b.pdf")


def test_validate_name():
    assert validate_name("minio-docs") == "minio-docs"
    for bad in ("", "Docs", "a_b", "x" * 41, "a/b"):
        with pytest.raises(ValueError):
            validate_name(bad)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "sources_root", str(tmp_path))
    (tmp_path / "demo" / "sub").mkdir(parents=True)
    (tmp_path / "demo" / "a.pdf").write_bytes(b"A")
    (tmp_path / "demo" / "sub" / "b.txt").write_bytes(b"B")
    (tmp_path / "demo" / ".hidden.txt").write_bytes(b"H")
    (tmp_path / "demo" / ".git").mkdir()
    (tmp_path / "demo" / ".git" / "x.txt").write_bytes(b"X")
    return tmp_path


def test_folder_lists_recursively_with_fingerprint(root):
    conn = FolderConnector("demo")
    items = {i.key: i for i in conn.list_items()}
    assert set(items) == {"a.pdf", "sub/b.txt"}
    assert items["a.pdf"].uri == f"file://{root / 'demo' / 'a.pdf'}"
    before = items["a.pdf"].fingerprint
    os.utime(root / "demo" / "sub" / "b.txt", None)
    assert {i.key: i for i in conn.list_items()}["a.pdf"].fingerprint == before
    time.sleep(0.01)
    (root / "demo" / "a.pdf").write_bytes(b"AA")
    assert {i.key: i for i in conn.list_items()}["a.pdf"].fingerprint != before


def test_folder_keys_are_nfc(root):
    (root / "demo" / unicodedata.normalize("NFD", "máy bơm.pdf")).write_bytes(b"M")
    keys = {i.key for i in FolderConnector("demo").list_items()}
    assert unicodedata.normalize("NFC", "máy bơm.pdf") in keys


def test_folder_path_must_stay_under_sources_root(root):
    for bad in ("../etc", "/etc", "demo/../../x"):
        with pytest.raises(ValueError):
            FolderConnector(bad)


def test_folder_missing_dir_raises_on_listing(root):
    with pytest.raises(FileNotFoundError):
        list(FolderConnector("nope").list_items())


def test_folder_fetch_copies_bytes(root, tmp_path):
    conn = FolderConnector("demo")
    item = next(i for i in conn.list_items() if i.key == "sub/b.txt")
    dest = tmp_path / "out.bin"
    result = conn.fetch(item, dest)
    assert dest.read_bytes() == b"B" and result.fingerprint == item.fingerprint and not result.not_modified


def test_build_connector_and_identity_fields(root):
    model = Connector(id=1, name="docs", kind="folder", config={"path": "demo"}, created_at="x")
    assert isinstance(build_connector(model), FolderConnector)
    assert IDENTITY_FIELDS["folder"] == {"path"}

"""S3-compatible connector (moto in-process S3)."""

import boto3
import pytest
from moto import mock_aws

from src.connectors.s3 import S3Connector

SECRET = "super-secret-value-123"


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("TESTS3_ACCESS_KEY", "AKIAEXAMPLE")
    monkeypatch.setenv("TESTS3_SECRET_KEY", SECRET)
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="rag-docs")
        yield client


def _conn(**kw):
    return S3Connector(bucket="rag-docs", credentials_env="TESTS3", **kw)


def test_lists_with_etag_and_pagination(s3):
    for i in range(1100):
        s3.put_object(Bucket="rag-docs", Key=f"bulk/{i:04d}.txt", Body=f"doc {i}".encode())
    items = list(_conn().list_items())
    assert len(items) == 1100
    first = items[0]
    assert first.key == "bulk/0000.txt" and first.uri == "s3://rag-docs/bulk/0000.txt"
    assert first.fingerprint and '"' not in first.fingerprint and first.size == len(b"doc 0")


def test_etag_changes_with_content(s3):
    s3.put_object(Bucket="rag-docs", Key="a.pdf", Body=b"one")
    before = next(_conn().list_items()).fingerprint
    s3.put_object(Bucket="rag-docs", Key="a.pdf", Body=b"two")
    assert next(_conn().list_items()).fingerprint != before


def test_prefix_scoping(s3):
    s3.put_object(Bucket="rag-docs", Key="manuals/x/a.pdf", Body=b"A")
    s3.put_object(Bucket="rag-docs", Key="other/b.pdf", Body=b"B")
    items = list(_conn(prefix="manuals/").list_items())
    assert [i.key for i in items] == ["x/a.pdf"]
    assert items[0].uri == "s3://rag-docs/manuals/x/a.pdf"


def test_fetch_downloads(s3, tmp_path):
    s3.put_object(Bucket="rag-docs", Key="docs/a.pdf", Body=b"PDFBYTES")
    conn = _conn(prefix="docs")
    item = next(conn.list_items())
    result = conn.fetch(item, tmp_path / "a.pdf")
    assert (tmp_path / "a.pdf").read_bytes() == b"PDFBYTES" and result.fingerprint == item.fingerprint


def test_folder_markers_skipped(s3):
    s3.put_object(Bucket="rag-docs", Key="folder/", Body=b"")
    s3.put_object(Bucket="rag-docs", Key="folder/a.txt", Body=b"A")
    assert [i.key for i in _conn().list_items()] == ["folder/a.txt"]


def test_missing_credentials_env_raises_without_leaking(monkeypatch):
    monkeypatch.setenv("HALF_ACCESS_KEY", "AKIA")
    monkeypatch.delenv("HALF_SECRET_KEY", raising=False)
    with pytest.raises(ValueError) as e:
        S3Connector(bucket="b", credentials_env="HALF")
    assert "HALF_SECRET_KEY" in str(e.value)


def test_listing_error_does_not_leak_secret(s3):
    conn = _conn()
    conn.bucket = "does-not-exist"
    with pytest.raises(Exception) as e:
        list(conn.list_items())
    assert SECRET not in str(e.value) and SECRET not in repr(conn.__dict__)

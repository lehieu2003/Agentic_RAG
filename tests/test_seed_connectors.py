"""scripts/seed_connectors.py declares the demo sources once, however often it runs."""

import pytest
from fastapi.testclient import TestClient

from scripts import seed_connectors
from src.api.main import app


class _EmptySource:
    def list_items(self):
        return iter(())


@pytest.fixture
def client(monkeypatch):
    # Creating a connector lists its source once; the demo sources (MinIO, a public
    # site) are not reachable from tests.
    monkeypatch.setattr("src.application.connector_service.build_connector", lambda c: _EmptySource())
    with TestClient(app) as c:
        yield c


def test_seed_idempotent(client):
    first = seed_connectors.seed(client)
    second = seed_connectors.seed(client)
    listed = client.get("/api/v1/connectors").json()
    assert sorted(c["name"] for c in listed) == ["demo-folder", "fastapi-docs", "s3-docs"]
    assert sorted(first) == ["demo-folder", "fastapi-docs", "s3-docs"] and second == []
    by_name = {c["name"]: c for c in listed}
    assert by_name["s3-docs"]["schedule_minutes"] == 15
    assert by_name["s3-docs"]["config"]["credentials_env"] == "S3"
    assert by_name["fastapi-docs"]["schedule_minutes"] == 60
    # Demo sources keep the empty-listing guard: a store restarting empty must not wipe documents.
    assert not any(c["config"].get("allow_empty") for c in listed)


def test_seed_reports_rejected_connector(client, monkeypatch):
    monkeypatch.setattr(seed_connectors, "DEMO_CONNECTORS", [{"name": "Bad_Name", "kind": "folder", "config": {"path": "demo"}}])
    with pytest.raises(seed_connectors.SeedError, match="Bad_Name"):
        seed_connectors.seed(client)

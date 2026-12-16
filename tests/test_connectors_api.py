"""HTTP API for connectors and sync jobs."""

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.config import settings
from src.storage.connector_store import ConnectorStore


@pytest.fixture
def sources(tmp_path, monkeypatch):
    root = tmp_path / "sources"
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "a.txt").write_text("A " * 50)
    (root / "demo" / "b.pdf").write_bytes(b"%PDF")
    monkeypatch.setattr(settings, "sources_root", str(root))
    return root


@pytest.fixture
def client(sources):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _create(client, name="demo", **kw):
    body = {"name": name, "kind": "folder", "config": {"path": "demo"}, **kw}
    return client.post("/api/v1/connectors", json=body)


def test_create_validates_and_counts_items(client):
    r = _create(client, schedule_minutes=15)
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["name"], body["kind"], body["item_count"], body["schedule_minutes"]) == ("demo", "folder", 2, 15)
    assert _create(client).status_code == 409
    assert _create(client, name="Bad_Name").status_code == 422
    r = client.post("/api/v1/connectors", json={"name": "gone", "kind": "folder", "config": {"path": "missing"}})
    assert r.status_code == 422 and "not found" in r.json()["detail"].lower()
    r = client.post("/api/v1/connectors", json={"name": "esc", "kind": "folder", "config": {"path": "../.."}})
    assert r.status_code == 422


def test_config_never_contains_secrets(client):
    r = client.post("/api/v1/connectors", json={
        "name": "s3x", "kind": "s3",
        "config": {"bucket": "b", "credentials_env": "MINIO", "secret_key": "leak"},
    })
    assert r.status_code == 422 and "secret_key" in r.json()["detail"]


def test_list_shows_last_job(client):
    c = _create(client).json()
    client.post(f"/api/v1/connectors/{c['id']}/sync")
    listed = client.get("/api/v1/connectors").json()
    assert listed[0]["name"] == "demo" and listed[0]["last_job"]["status"] == "queued"


def test_patch_identity_field_rejected(client):
    c = _create(client).json()
    r = client.patch(f"/api/v1/connectors/{c['id']}", json={"config": {"path": "other"}})
    assert r.status_code == 422 and "recreate" in r.json()["detail"]


def test_patch_schedule_enabled_and_options(client):
    c = _create(client).json()
    r = client.patch(f"/api/v1/connectors/{c['id']}",
                     json={"schedule_minutes": 30, "enabled": False, "config": {"allow_empty": True}})
    assert r.status_code == 200
    body = r.json()
    assert (body["schedule_minutes"], body["enabled"], body["config"]["allow_empty"]) == (30, False, True)
    r = client.patch(f"/api/v1/connectors/{c['id']}", json={"schedule_minutes": None})
    assert r.json()["schedule_minutes"] is None
    assert client.patch("/api/v1/connectors/999999", json={"enabled": True}).status_code == 404


def test_sync_now_queues_retry_failed_job(client):
    c = _create(client).json()
    r = client.post(f"/api/v1/connectors/{c['id']}/sync")
    assert r.status_code == 202
    job = r.json()
    assert (job["trigger"], job["retry_failed"], job["status"]) == ("manual", True, "queued")
    assert client.post(f"/api/v1/connectors/{c['id']}/sync").status_code == 409
    d = _create(client, name="off", enabled=False).json()
    assert client.post(f"/api/v1/connectors/{d['id']}/sync").status_code == 409


def test_delete_queues_delete_job(client):
    c = _create(client).json()
    client.post(f"/api/v1/connectors/{c['id']}/sync")
    assert client.delete(f"/api/v1/connectors/{c['id']}").status_code == 409
    store = ConnectorStore(app.state.db_pool)
    job = store.claim("t")
    store.finish(job.id, "succeeded", {})
    r = client.delete(f"/api/v1/connectors/{c['id']}")
    assert r.status_code == 202 and r.json()["kind"] == "delete"


def test_jobs_pagination_and_lookup(client):
    c = _create(client).json()
    store = ConnectorStore(app.state.db_pool)
    for _ in range(3):
        j = store.enqueue(c["id"], "sync", "manual", False)
        store.finish(j.id, "succeeded", {"added": 1})
    page = client.get(f"/api/v1/connectors/{c['id']}/jobs?limit=2&offset=0").json()
    assert page["total"] == 3 and len(page["items"]) == 2
    one = client.get(f"/api/v1/sync-jobs/{page['items'][0]['id']}")
    assert one.status_code == 200 and one.json()["counts"] == {"added": 1}
    assert client.get("/api/v1/sync-jobs/00000000-0000-0000-0000-000000000000").status_code == 404


def test_files_list_shows_connector(client, monkeypatch):
    store = ConnectorStore(app.state.db_pool)
    c = store.create("docs", "folder", {"path": "demo"}, None)
    store.upsert_item(c.id, "a.txt", "docs__a.txt", status="active")
    upload_dir = __import__("pathlib").Path(settings.upload_dir)
    (upload_dir / "docs__a.txt").write_text("x")
    (upload_dir / "mine.txt").write_text("y")
    monkeypatch.setattr(app.state.retriever, "get_indexed_doc_names", lambda: {"docs__a.txt", "mine.txt"})
    files = {f["filename"]: f.get("connector") for f in client.get("/api/v1/files").json()}
    assert files == {"docs__a.txt": "docs", "mine.txt": None}

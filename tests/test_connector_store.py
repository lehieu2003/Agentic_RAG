"""ConnectorStore: connectors, item state and the Postgres-backed sync job queue."""

import threading

import pytest

from src.domain.exceptions import ConflictError
from src.storage.connector_store import ConnectorStore
from src.storage.db import downgrade, run_migrations


@pytest.fixture
def store(db_pool):
    return ConnectorStore(db_pool)


def _folder(store, name="docs", **kw):
    return store.create(name, "folder", {"path": "demo"}, kw.pop("schedule_minutes", None), **kw)


def _age_job(db_pool, job_id, column, minutes):
    with db_pool.connection() as conn:
        conn.execute(
            f"UPDATE sync_jobs SET {column} = now() - make_interval(mins => %s) WHERE id = %s",
            (minutes, job_id),
        )


def test_create_and_duplicate_name(store):
    c = _folder(store)
    assert c.name == "docs" and c.kind == "folder" and c.enabled and c.config == {"path": "demo"}
    with pytest.raises(ConflictError):
        _folder(store)
    store.soft_delete(c.id)
    assert store.get(c.id) is None
    assert [x.name for x in store.list()] == []
    again = _folder(store)
    assert again.id != c.id


def test_update_fields(store):
    c = _folder(store)
    u = store.update(c.id, enabled=False, schedule_minutes=30, config_patch={"max_pages": 5})
    assert (u.enabled, u.schedule_minutes, u.config) == (False, 30, {"path": "demo", "max_pages": 5})


def test_enqueue_one_active_job_per_connector(store):
    c = _folder(store)
    job = store.enqueue(c.id, "sync", "manual", retry_failed=True)
    assert job is not None and job.status == "queued" and job.retry_failed
    assert store.enqueue(c.id, "sync", "manual", retry_failed=True) is None
    store.finish(job.id, "succeeded", {"added": 1})
    assert store.job(job.id).status == "succeeded"
    assert store.enqueue(c.id, "sync", "schedule", retry_failed=False) is not None


def test_claim_skip_locked(store):
    c = _folder(store)
    store.enqueue(c.id, "sync", "manual", retry_failed=False)
    got, barrier = [], threading.Barrier(2)

    def worker(wid):
        barrier.wait()
        got.append(store.claim(wid))

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    claimed = [j for j in got if j is not None]
    assert len(claimed) == 1
    assert claimed[0].status == "running" and claimed[0].started_at is not None
    assert store.claim("w3") is None


def test_enqueue_due_respects_schedule(store, db_pool):
    due = _folder(store, "due", schedule_minutes=10)
    recent = _folder(store, "recent", schedule_minutes=10)
    _folder(store, "off", schedule_minutes=10, enabled=False)
    _folder(store, "manual")
    for c, mins in ((due, 11), (recent, 5)):
        j = store.enqueue(c.id, "sync", "schedule", retry_failed=False)
        store.finish(j.id, "succeeded", {})
        _age_job(db_pool, j.id, "finished_at", mins)
    assert store.enqueue_due() == 1
    jobs, _ = store.jobs(due.id, 10, 0)
    queued = [j for j in jobs if j.status == "queued"]
    assert len(queued) == 1 and queued[0].trigger == "schedule"
    assert store.enqueue_due() == 0


def test_never_synced_scheduled_connector_is_due(store):
    _folder(store, "fresh", schedule_minutes=60)
    assert store.enqueue_due() == 1


def test_fail_stale(store, db_pool):
    c = _folder(store)
    store.enqueue(c.id, "sync", "manual", retry_failed=False)
    job = store.claim("w1")
    _age_job(db_pool, job.id, "heartbeat_at", 6)
    assert store.fail_stale(300) == 1
    failed = store.job(job.id)
    assert failed.status == "failed" and "worker lost" in failed.error


def test_heartbeat_keeps_job_alive(store, db_pool):
    c = _folder(store)
    store.enqueue(c.id, "sync", "manual", retry_failed=False)
    job = store.claim("w1")
    _age_job(db_pool, job.id, "heartbeat_at", 6)
    store.heartbeat(job.id)
    assert store.fail_stale(300) == 0


def test_items_and_owner_of(store):
    c = _folder(store)
    store.upsert_item(c.id, "a/b.pdf", "docs__a__b.pdf", fingerprint="f1", sha256="s1", status="active")
    store.upsert_item(c.id, "a/b.pdf", "docs__a__b.pdf", attempted_fingerprint="f2", status="failed",
                      last_error="boom")
    item = store.items(c.id)["a/b.pdf"]
    assert (item.fingerprint, item.attempted_fingerprint, item.status, item.last_error) == (
        "f1", "f2", "failed", "boom")
    assert store.owner_of("docs__a__b.pdf") == "docs"
    store.upsert_item(c.id, "a/b.pdf", "docs__a__b.pdf", status="deleted")
    assert store.owner_of("docs__a__b.pdf") is None
    assert store.owner_of("other.pdf") is None


def test_jobs_pagination(store):
    c = _folder(store)
    for _ in range(3):
        j = store.enqueue(c.id, "sync", "manual", retry_failed=False)
        store.finish(j.id, "succeeded", {})
    page, total = store.jobs(c.id, limit=2, offset=0)
    assert total == 3 and len(page) == 2


def test_migration_downgrade_upgrade(db_url, db_pool):
    try:
        downgrade(db_url, "0002_lineage")
        with db_pool.connection() as conn:
            names = {r["table_name"] for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public'").fetchall()}
        assert "connectors" not in names
    finally:
        run_migrations(db_url)

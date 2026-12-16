"""Worker loop: claims queued jobs exactly once, heartbeats, records outcomes."""

import threading
import time

import pytest

from src.storage.connector_store import ConnectorStore
from src.worker.loop import Worker


class FakeRunner:
    def __init__(self, sleep_s=0.0, fail=False):
        self.sleep_s, self.fail = sleep_s, fail
        self.ran = []
        self._lock = threading.Lock()

    def run(self, job):
        with self._lock:
            self.ran.append(job.id)
        time.sleep(self.sleep_s)
        if self.fail:
            raise RuntimeError("listing failed: boom")
        return "succeeded", {"added": 1}


@pytest.fixture
def store(db_pool):
    return ConnectorStore(db_pool)


def _connector(store, name):
    return store.create(name, "folder", {"path": "demo"}, None)


def test_tick_runs_queued_job_and_records_counts(store):
    c = _connector(store, "a")
    job = store.enqueue(c.id, "sync", "manual", False)
    runner = FakeRunner()
    worker = Worker(store, runner, "w1", poll_s=0.01)
    assert worker.tick() is True
    done = store.job(job.id)
    assert (done.status, done.counts, done.worker_id) == ("succeeded", {"added": 1}, "w1")
    assert worker.tick() is False


def test_tick_enqueues_due_scheduled_jobs(store):
    store.create("sched", "folder", {"path": "demo"}, 5)
    runner = FakeRunner()
    assert Worker(store, runner, "w1").tick() is True and len(runner.ran) == 1


def test_two_workers_never_run_same_job(store):
    for name in ("a", "b", "c"):
        store.enqueue(_connector(store, name).id, "sync", "manual", False)
    runner = FakeRunner(sleep_s=0.05)
    workers = [Worker(store, runner, f"w{i}", poll_s=0.01) for i in range(2)]

    def drain(w):
        while w.tick():
            pass

    threads = [threading.Thread(target=drain, args=(w,)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(runner.ran) == 3 and len(set(runner.ran)) == 3


def test_heartbeat_updates_while_running(store):
    c = _connector(store, "a")
    job = store.enqueue(c.id, "sync", "manual", False)
    seen = []

    class Watching(FakeRunner):
        def run(self, j):
            first = store.job(j.id).heartbeat_at
            time.sleep(1.3)
            seen.append((first, store.job(j.id).heartbeat_at))
            return "succeeded", {}

    Worker(store, Watching(), "w1", heartbeat_s=0.2).tick()
    first, later = seen[0]
    assert later > first
    assert store.job(job.id).status == "succeeded"


def test_runner_exception_marks_job_failed(store):
    c = _connector(store, "a")
    job = store.enqueue(c.id, "sync", "manual", False)
    Worker(store, FakeRunner(fail=True), "w1").tick()
    failed = store.job(job.id)
    assert failed.status == "failed" and "boom" in failed.error


def test_run_forever_stops(store):
    stop = threading.Event()
    worker = Worker(store, FakeRunner(), "w1", poll_s=0.01)
    t = threading.Thread(target=worker.run_forever, args=(stop,))
    t.start()
    time.sleep(0.1)
    stop.set()
    t.join(2)
    assert not t.is_alive()


def test_main_refuses_without_qdrant_url(monkeypatch):
    from src.config import settings
    from src.worker.__main__ import main

    monkeypatch.setattr(settings, "qdrant_url", "")
    with pytest.raises(SystemExit) as e:
        main()
    assert "QDRANT_URL" in str(e.value)


def test_restarted_worker_fails_its_own_interrupted_job_at_once(store):
    """A container restart keeps the worker id; its half-done job must not wait 5 min for fail_stale."""
    mine = store.enqueue(_connector(store, "a").id, "sync", "manual", False)
    store.claim("host-1")
    other = store.enqueue(_connector(store, "b").id, "sync", "manual", False)
    store.claim("other-1")
    stop = threading.Event()
    stop.set()
    Worker(store, FakeRunner(), "host-1", poll_s=0.01).run_forever(stop)
    interrupted = store.job(mine.id)
    assert interrupted.status == "failed" and "restarted" in interrupted.error
    assert store.job(other.id).status == "running"
    assert store.enqueue(interrupted.connector_id, "sync", "manual", False) is not None

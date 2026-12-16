"""Incremental sync: only changed items are fetched and re-ingested; sources that
disappear or go empty never wipe the index."""

import os
import time

import pymupdf
import pytest

from src.application.ingestion_service import IngestionService
from src.application.sync_runner import SyncError, SyncRunner
from src.config import settings
from src.connectors.registry import build_connector
from src.storage.connector_store import ConnectorStore
from src.storage.document_registry import DocumentRegistry
from src.storage.file_archive import FileArchive
from src.storage.lineage_store import LineageStore
from tests.helpers import MemoryRetriever

TEXT_A = "may bom ly tam van hanh on dinh " * 30
TEXT_B = "van tiet luu dieu chinh luu luong " * 30


class RecordingEmitter:
    def __init__(self):
        self.events = []

    def run_started(self, run_id, doc_name, source_uri, parent=None):
        self.events.append(("run_started", doc_name, parent))

    def run_completed(self, run_id, doc_name, source_uri, version, parent=None):
        self.events.append(("run_completed", doc_name, parent))

    def run_failed(self, run_id, doc_name, source_uri, error, parent=None):
        self.events.append(("run_failed", doc_name, parent))

    def sync_started(self, job_id, connector_name, source_uri):
        self.events.append(("sync_started", connector_name, job_id))

    def sync_completed(self, job_id, connector_name, source_uri, counts):
        self.events.append(("sync_completed", connector_name, counts))

    def sync_failed(self, job_id, connector_name, source_uri, error):
        self.events.append(("sync_failed", connector_name, error))


class Spy:
    """Wraps a real connector, counting fetches; can make listing fail."""

    def __init__(self, inner):
        self.inner, self.kind, self.fetches, self.fail_listing = inner, inner.kind, 0, False

    def list_items(self):
        if self.fail_listing:
            raise ConnectionError("source unreachable")
        return self.inner.list_items()

    def fetch(self, item, dest, previous_fingerprint=None):
        self.fetches += 1
        return self.inner.fetch(item, dest, previous_fingerprint)


@pytest.fixture
def src_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "sources_root", str(tmp_path / "sources"))
    d = tmp_path / "sources" / "demo"
    d.mkdir(parents=True)
    return d


@pytest.fixture
def env(db_pool, isolated_upload_dir, src_dir):
    store = ConnectorStore(db_pool)
    retriever = MemoryRetriever()
    emitter = RecordingEmitter()
    ingestion = IngestionService(
        retriever=retriever, registry=DocumentRegistry(db_pool), lineage=LineageStore(db_pool),
        archive=FileArchive(isolated_upload_dir), connectors=store, emitter=emitter,
    )
    spies = {}

    def build(connector):
        spies.setdefault(connector.id, Spy(build_connector(connector)))
        return spies[connector.id]

    runner = SyncRunner(store, ingestion, emitter, build=build)
    connector = store.create("demo", "folder", {"path": "demo"}, 15)

    class Env:
        pass

    e = Env()
    e.store, e.retriever, e.ingestion, e.emitter, e.runner, e.connector, e.spies = (
        store, retriever, ingestion, emitter, runner, connector, spies)
    e.spy = lambda: spies[connector.id]
    return e


def _sync(env, retry_failed=False, trigger="schedule"):
    job = env.store.enqueue(env.connector.id, "sync", trigger, retry_failed)
    env.store.claim("test")
    status, counts = env.runner.run(job)
    env.store.finish(job.id, status, counts)
    return status, counts, job


def _write(path, text, bump=True):
    path.write_text(text, encoding="utf-8")
    if bump:  # make sure mtime moves even on fast filesystems
        t = time.time() + 2
        os.utime(path, (t, t))


def _docs(env):
    return env.retriever.get_indexed_versions()


def test_first_sync_adds_all(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    (src_dir / "sub").mkdir()
    _write(src_dir / "sub" / "b.txt", TEXT_B)
    status, counts, _ = _sync(env)
    assert status == "succeeded"
    assert counts == {"added": 2, "updated": 0, "unchanged": 0, "deleted": 0, "failed": 0, "skipped": 0}
    assert _docs(env) == {("demo__a.txt", 1), ("demo__sub__b.txt", 1)}


def test_second_sync_unchanged_no_fetch(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    _sync(env)
    before = env.spy().fetches
    status, counts, _ = _sync(env)
    assert status == "succeeded" and counts["unchanged"] == 1 and counts["added"] == 0
    assert env.spy().fetches == before


def test_modified_file_new_version_only_that_doc(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    _write(src_dir / "b.txt", TEXT_B)
    _sync(env)
    _write(src_dir / "a.txt", TEXT_A + " ban moi")
    status, counts, _ = _sync(env)
    assert (counts["updated"], counts["unchanged"]) == (1, 1)
    assert _docs(env) == {("demo__a.txt", 2), ("demo__b.txt", 1)}


def test_same_bytes_new_mtime_is_unchanged(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    _sync(env)
    _write(src_dir / "a.txt", TEXT_A)  # touched, same content
    fetches = env.spy().fetches
    status, counts, _ = _sync(env)
    assert counts["unchanged"] == 1 and env.spy().fetches == fetches + 1
    assert _docs(env) == {("demo__a.txt", 1)}
    fetches = env.spy().fetches
    _sync(env)
    assert env.spy().fetches == fetches  # new fingerprint was stored


def test_removed_file_deleted(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    _write(src_dir / "b.txt", TEXT_B)
    _sync(env)
    (src_dir / "b.txt").unlink()
    status, counts, _ = _sync(env)
    assert counts["deleted"] == 1 and _docs(env) == {("demo__a.txt", 1)}
    assert env.store.items(env.connector.id)["b.txt"].status == "deleted"
    assert env.store.owner_of("demo__b.txt") is None


def test_listing_error_fails_without_deleting(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    _sync(env)
    env.spy().fail_listing = True
    job = env.store.enqueue(env.connector.id, "sync", "manual", False)
    with pytest.raises(SyncError, match="unreachable"):
        env.runner.run(job)
    assert _docs(env) == {("demo__a.txt", 1)}
    assert ("sync_failed", "demo", "listing failed: source unreachable") in env.emitter.events


def test_empty_listing_guard(env, src_dir, db_pool):
    _write(src_dir / "a.txt", TEXT_A)
    _sync(env)
    (src_dir / "a.txt").unlink()
    job = env.store.enqueue(env.connector.id, "sync", "manual", False)
    with pytest.raises(SyncError, match="0 items"):
        env.runner.run(job)
    env.store.finish(job.id, "failed", {}, "x")
    assert _docs(env) == {("demo__a.txt", 1)}
    env.store.update(env.connector.id, config_patch={"allow_empty": True})
    env.connector = env.store.get(env.connector.id)
    status, counts, _ = _sync(env)
    assert counts["deleted"] == 1 and _docs(env) == set()


def _bad_pdf(path):
    path.write_bytes(b"%PDF-1.4 definitely not a real pdf")
    t = time.time() + 2
    os.utime(path, (t, t))


def test_failed_item_not_retried_until_changed(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    _bad_pdf(src_dir / "broken.pdf")
    status, counts, _ = _sync(env)
    assert status == "partial" and counts["failed"] == 1
    item = env.store.items(env.connector.id)["broken.pdf"]
    assert item.status == "failed" and item.last_error
    fetches = env.spy().fetches
    status, counts, _ = _sync(env)  # scheduled: known-bad file is skipped, not fetched
    assert status == "succeeded" and counts["skipped"] == 1 and counts["failed"] == 0
    assert env.spy().fetches == fetches
    status, counts, _ = _sync(env, retry_failed=True, trigger="manual")  # "sync now" retries it
    assert counts["failed"] == 1 and env.spy().fetches == fetches + 1
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 72), "Bom ly tam da sua file " * 5)
    (src_dir / "broken.pdf").write_bytes(doc.tobytes())
    t = time.time() + 4
    os.utime(src_dir / "broken.pdf", (t, t))
    status, counts, _ = _sync(env)  # changed at the source: retried even on schedule
    assert status == "succeeded" and counts["added"] == 1


def test_unsupported_extension_skipped(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    (src_dir / "table.xlsx").write_bytes(b"PK..")
    status, counts, _ = _sync(env)
    assert status == "succeeded" and counts["skipped"] == 1 and counts["failed"] == 0
    assert env.store.items(env.connector.id)["table.xlsx"].status == "unsupported"
    assert env.spy().fetches == 1


def test_drift_repair(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    _sync(env)
    env.ingestion.remove_document("demo__a.txt")  # gone from the index, source unchanged
    status, counts, _ = _sync(env)
    assert counts["updated"] + counts["added"] == 1
    assert _docs(env) == {("demo__a.txt", 2)}


def test_delete_job_removes_all_docs_and_soft_deletes(env, src_dir):
    _write(src_dir / "a.txt", TEXT_A)
    _write(src_dir / "b.txt", TEXT_B)
    _sync(env)
    job = env.store.enqueue(env.connector.id, "delete", "manual", False)
    status, counts = env.runner.run(job)
    assert status == "succeeded" and counts["deleted"] == 2
    assert _docs(env) == set() and env.store.get(env.connector.id) is None
    assert env.store.owner_of("demo__a.txt") is None


def test_runs_link_to_job_and_parent_facet(env, src_dir, db_pool):
    _write(src_dir / "a.txt", TEXT_A)
    _, _, job = _sync(env)
    with db_pool.connection() as conn:
        run = conn.execute("SELECT sync_job_id FROM ingestion_runs WHERE doc_name = 'demo__a.txt'").fetchone()
    assert run["sync_job_id"] == job.id
    started = [e for e in env.emitter.events if e[0] == "run_started"]
    assert started == [("run_started", "demo__a.txt", (job.id, "sync_demo"))]
    assert env.emitter.events[0] == ("sync_started", "demo", job.id)
    assert env.emitter.events[-1][0] == "sync_completed"


def test_connector_items_survive_nfd_names(env, src_dir):
    import unicodedata
    _write(src_dir / unicodedata.normalize("NFD", "máy bơm.txt"), TEXT_A)
    _sync(env)
    status, counts, _ = _sync(env)
    assert counts["unchanged"] == 1 and counts["added"] == 0
    assert _docs(env) == {(unicodedata.normalize("NFC", "demo__máy bơm.txt"), 1)}


def _sync_connector(env, connector):
    job = env.store.enqueue(connector.id, "sync", "manual", False)
    env.store.claim("test")
    status, counts = env.runner.run(job)
    env.store.finish(job.id, status, counts)
    return status, counts


def test_recreated_connector_with_same_name_syncs(env, src_dir):
    """Delete-and-recreate (what the API tells users to do for identity changes) keeps working."""
    _write(src_dir / "a.txt", TEXT_A)
    _sync(env)
    job = env.store.enqueue(env.connector.id, "delete", "manual", False)
    env.store.claim("test")
    status, counts = env.runner.run(job)
    env.store.finish(job.id, status, counts)
    again = env.store.create("demo", "folder", {"path": "demo"}, 15)
    for _ in range(2):
        status, counts = _sync_connector(env, again)
        assert status == "succeeded"
    assert env.store.owner_of("demo__a.txt") == "demo"
    assert ("demo__a.txt", 2) in _docs(env)


def test_doc_name_collision_fails_only_the_colliding_item(env, src_dir):
    _write(src_dir / "a__b.txt", TEXT_A)
    (src_dir / "a").mkdir()
    _write(src_dir / "a" / "b.txt", TEXT_B)
    _write(src_dir / "c.txt", TEXT_B)
    status, counts, _ = _sync(env)
    assert status == "partial"
    assert (counts["added"], counts["failed"]) == (2, 1)
    assert {d for d, _ in _docs(env)} == {"demo__a__b.txt", "demo__c.txt"}
    versions_before = _docs(env)
    status, counts, _ = _sync(env)
    assert (status, counts["unchanged"], counts["failed"]) == ("partial", 2, 1)
    assert _docs(env) == versions_before  # the two items never overwrite each other


def test_empty_listing_guard_counts_items_whose_update_failed(env, src_dir, monkeypatch):
    _write(src_dir / "a.txt", TEXT_A)
    _sync(env)
    _write(src_dir / "a.txt", TEXT_B)

    def boom(*a, **k):
        raise RuntimeError("qdrant down")

    original = env.ingestion.ingest_connector_item
    monkeypatch.setattr(env.ingestion, "ingest_connector_item", boom)
    assert _sync(env)[0] == "partial"
    monkeypatch.setattr(env.ingestion, "ingest_connector_item", original)
    (src_dir / "a.txt").unlink()
    job = env.store.enqueue(env.connector.id, "sync", "schedule", False)
    env.store.claim("test")
    with pytest.raises(SyncError, match="0 items"):
        env.runner.run(job)
    assert _docs(env) == {("demo__a.txt", 1)}

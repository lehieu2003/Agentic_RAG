"""Worker loop over the Postgres job queue.

Each tick: fail jobs whose worker stopped heartbeating, enqueue scheduled
syncs that are due, then claim one queued job (``FOR UPDATE SKIP LOCKED``)
and run it while a side thread heartbeats.
"""

from __future__ import annotations

import logging
import threading

from src.storage.connector_store import ConnectorStore

logger = logging.getLogger(__name__)


class Worker:
    def __init__(
        self,
        store: ConnectorStore,
        runner,
        worker_id: str,
        poll_s: float = 5.0,
        heartbeat_s: float = 30.0,
        stale_after_s: int = 300,
    ) -> None:
        self.store = store
        self.runner = runner
        self.worker_id = worker_id
        self.poll_s = poll_s
        self.heartbeat_s = heartbeat_s
        self.stale_after_s = stale_after_s

    def tick(self) -> bool:
        """Do one round; True when a job ran."""
        lost = self.store.fail_stale(self.stale_after_s)
        if lost:
            logger.warning("Marked %d sync job(s) failed: worker lost", lost)
        self.store.enqueue_due()
        job = self.store.claim(self.worker_id)
        if job is None:
            return False

        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(self.heartbeat_s):
                try:
                    self.store.heartbeat(job.id)
                except Exception as e:
                    logger.warning("Heartbeat for job %s failed: %s", job.id, e)

        beater = threading.Thread(target=beat, name=f"heartbeat-{job.id}", daemon=True)
        beater.start()
        logger.info("Running %s job %s (connector %s, %s)", job.kind, job.id, job.connector_id, job.trigger)
        try:
            status, counts = self.runner.run(job)
            self.store.finish(job.id, status, counts)
            logger.info("Job %s %s: %s", job.id, status, counts)
        except Exception as e:
            logger.warning("Job %s failed: %s", job.id, e)
            self.store.finish(job.id, "failed", {}, str(e)[:1000])
        finally:
            stop.set()
            beater.join()
        return True

    def recover(self) -> int:
        """Fail jobs this worker id left running before a restart (the id is host-pid, stable in a container)."""
        n = self.store.fail_running_of(self.worker_id, "worker restarted while the job was running")
        if n:
            logger.warning("Marked %d interrupted sync job(s) of %s failed", n, self.worker_id)
        return n

    def run_forever(self, stop: threading.Event) -> None:
        try:
            self.recover()
        except Exception as e:
            logger.warning("Recovering interrupted jobs failed: %s", e)
        while not stop.is_set():
            try:
                if self.tick():
                    continue
            except Exception as e:  # database briefly unavailable, etc.
                logger.warning("Worker tick failed: %s", e)
            stop.wait(self.poll_s)

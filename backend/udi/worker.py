"""Execution worker: claims jobs from the queue and runs them with the Executor (data plane).

Reliability model
  * Lease + heartbeat: a background thread extends the lease while a job runs. If the worker is killed the lease
    lapses and another worker re-claims the job; the Executor resumes from committed checkpoints and per-chunk
    idempotency keys prevent duplicate writes.
  * Graceful shutdown (SIGTERM/SIGINT): the current chunk finishes and checkpoints, the run goes back to QUEUED
    and the job is nack'ed so another worker continues it immediately.
  * Poison protection: a job delivered more than `max_attempts` times fails its run instead of looping forever.
  * Config errors (deleted connection, missing run) fail the run and ack - they will not succeed on retry."""
from __future__ import annotations

import json
import logging
import os
import signal
import socket
import threading
import time
import uuid

from sqlalchemy import Engine, delete, insert, select, update
from sqlalchemy.orm import Session

from udi.engine.executor import Executor
from udi.engine.store import Store
from udi.jobs import Job, JobQueue, workers
from udi.notifications.service import notify_execution_finished, notify_execution_started
from udi.platform import models as m
from udi.platform.registry import build_registry
from udi.platform.security import SecretsProvider

log = logging.getLogger("udi.worker")


class Worker:
    def __init__(self, queue: JobQueue, engine: Engine, secrets: SecretsProvider, *, worker_id: str | None = None,
                 lease_s: float = 60.0, poll_s: float = 1.0, max_attempts: int = 5, base_url: str | None = None,
                 agent_signing_key: str | None = None):
        self.queue, self.engine, self.secrets = queue, engine, secrets
        self.id = worker_id or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.lease_s, self.poll_s, self.max_attempts = lease_s, poll_s, max_attempts
        self.base_url = base_url or os.environ.get("UDI_PUBLIC_URL")
        key = agent_signing_key or os.environ.get("UDI_AGENT_SIGNING_KEY")
        if key:  # lets connections bound to a Secure Agent run from this worker process
            from udi.agent.gateway import AgentGateway, set_gateway
            set_gateway(AgentGateway(engine, key))
        self.store = Store(engine, create_tables=False)
        from udi.files import catalog
        catalog.configure(engine)  # the managed_files connector reads uploaded files through this process's database handle
        self._stop = threading.Event()
        self._started = time.time()
        self._done = 0

    # ---- lifecycle
    def stop(self) -> None:
        self._stop.set()

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: self.stop())

    def run_forever(self) -> None:
        log.info("worker %s started", self.id)
        self._register(None)
        while not self._stop.is_set():
            try:
                if not self.run_once():
                    self._register(None)
                    self._stop.wait(self.poll_s)
            except Exception:  # noqa: BLE001 - never let the loop die on a transient infra error
                log.exception("worker loop error")
                self._stop.wait(self.poll_s)
        self._unregister()
        log.info("worker %s stopped", self.id)

    def drain(self, limit: int = 1000) -> int:
        """Process jobs until the queue has nothing claimable (tests, inline mode)."""
        n = 0
        while n < limit and self.run_once():
            n += 1
        return n

    # ---- one job
    def run_once(self) -> bool:
        if self._stop.is_set():  # a stopping worker must not take (or re-take) work
            return False
        job = self.queue.claim(self.id, self.lease_s)
        if not job:
            return False
        run_id = job.payload.get("run_id", "")
        self._register(run_id)
        lost = threading.Event()
        hb_stop = threading.Event()

        def beat() -> None:
            while not hb_stop.wait(self.lease_s / 3):
                try:
                    if not self.queue.heartbeat(job.id, self.id, self.lease_s):
                        lost.set()
                        return
                    self._register(run_id)
                except Exception:  # noqa: BLE001
                    log.exception("heartbeat failed")

        hb = threading.Thread(target=beat, daemon=True)
        hb.start()
        try:
            self._handle(job, lost)
        finally:
            hb_stop.set()
            hb.join(timeout=2)
            self._register(None)
        return True

    def _handle(self, job: Job, lost: threading.Event) -> None:
        run_id, only = job.payload.get("run_id"), job.payload.get("targets")
        info = self.store.run_info(run_id) if run_id else None
        if not info:
            log.error("job %s references unknown run %s; dropping", job.id, run_id)
            self.queue.ack(job.id, self.id)
            return
        if info["status"] in ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED") and not only:
            self.queue.ack(job.id, self.id)  # stale duplicate delivery of a finished run
            return
        if job.attempts > self.max_attempts:
            self.store.set_run_status(run_id, "FAILED", error=f"gave up after {job.attempts - 1} delivery attempts")
            self.store.mark_unfinished_targets(run_id, "FAILED", "gave up after repeated worker failures")
            self.queue.ack(job.id, self.id)
            return
        if info.get("agent_id"):  # whole execution on a Secure Agent: this worker only HANDS OFF; the engine runs in the customer's network
            self._hand_off(job, info, only)
            return
        try:
            with Session(self.engine) as db:
                env = db.scalar(select(m.Environment).where(m.Environment.org_id == info["org_id"],
                                                            m.Environment.code == info["environment_code"]))
                if not env:
                    raise LookupError(f"environment {info['environment_code']} no longer exists")
                registry = build_registry(db, info["org_id"], env, self.secrets, True)
        except Exception as e:  # noqa: BLE001 - configuration problem: retrying cannot help
            log.error("run %s cannot start: %s", run_id, e)
            self.store.set_run_status(run_id, "FAILED", error=f"cannot resolve connections: {e}")
            self.store.mark_unfinished_targets(run_id, "FAILED", "cannot resolve connections")
            self.queue.ack(job.id, self.id)
            return
        ex = Executor(registry, self.store, should_stop=lambda: self._stop.is_set() or lost.is_set())
        if info["status"] == "QUEUED" and not only:
            notify_execution_started(self.engine, self.store, run_id, self.base_url)  # never raises
        try:
            result = ex.execute(run_id, only)
        except Exception:  # noqa: BLE001 - unexpected infra failure (DB down...): let the lease expire / nack
            log.exception("run %s crashed; releasing job", run_id)
            self.queue.nack(job.id, self.id)
            return
        if lost.is_set():  # someone else owns the job now; do not touch the queue
            log.warning("lease lost for run %s", run_id)
            return
        if result.status == "QUEUED":  # interrupted by shutdown: hand back for immediate redelivery
            self.queue.nack(job.id, self.id)
        else:
            self.queue.ack(job.id, self.id)
            self._done += 1
            if result.status in ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS"):
                notify_execution_finished(self.engine, self.store, run_id, self.base_url)  # never raises

    def _hand_off(self, job: Job, info: dict, only) -> None:
        from udi.agent.gateway import get_gateway
        from udi.platform import agent_exec
        from udi.sdk import ConnectorError
        run_id = info["id"]
        if info["status"] == "QUEUED" and self.store.control(run_id) == "CANCEL":  # cancelled before the agent ever got it
            self.store.mark_unfinished_targets(run_id, "CANCELLED")
            self.store.set_run_status(run_id, "CANCELLED")
            self.store.set_control(run_id, None)
            self.queue.ack(job.id, self.id)
            return

        def fail(code: str, message: str) -> None:
            self.store.set_run_status(run_id, "FAILED", error=f"{code}: {message}"[:300])
            self.store.mark_unfinished_targets(run_id, "FAILED", f"{code}")
            self.queue.ack(job.id, self.id)
            notify_execution_finished(self.engine, self.store, run_id, self.base_url)

        try:
            with Session(self.engine) as db:
                env = db.scalar(select(m.Environment).where(m.Environment.org_id == info["org_id"], m.Environment.code == info["environment_code"]))
                if not env or agent_exec.agent_for(env) != info["agent_id"]:
                    raise agent_exec.AgentExecError("AGENT_EXEC_CHANGED", "this environment no longer runs executions on that Secure Agent")
                plan = agent_exec.plan(db, info["org_id"], env, json.loads(self.store.flow_json(run_id)), info["agent_id"])
            agent_exec.hand_off(get_gateway(), self.store, info, plan, only)
            self.queue.ack(job.id, self.id)  # the agent owns the run now; it reports progress and the final status
        except agent_exec.AgentExecError as e:
            log.error("run %s cannot be handed to its agent: %s", run_id, e.message)
            fail(e.code, e.message)
        except ConnectorError as e:
            if e.retryable:  # offline / timed out: leave the job un-acked so the lease lapses and it is redelivered later (bounded by max_attempts)
                log.warning("run %s: agent not ready (%s); will retry after the lease", run_id, e.code)
                return
            log.error("run %s was refused by its agent: %s", run_id, e.code)
            fail(e.code, str(e))
        except Exception:  # noqa: BLE001 - infra trouble: release for redelivery
            log.exception("run %s hand-off crashed", run_id)
            self.queue.nack(job.id, self.id)

    # ---- worker registry (health monitoring)
    def _register(self, current_run: str | None) -> None:
        now = time.time()
        try:
            with self.engine.begin() as c:
                n = c.execute(update(workers).where(workers.c.id == self.id)
                              .values(last_seen=now, current_run=current_run, jobs_done=self._done)).rowcount
                if not n:
                    c.execute(insert(workers).values(id=self.id, host=socket.gethostname(), pid=os.getpid(),
                                                     started_at=self._started, last_seen=now,
                                                     current_run=current_run, jobs_done=self._done))
        except Exception:  # noqa: BLE001 - monitoring must never break execution
            log.exception("worker registry update failed")

    def _unregister(self) -> None:
        try:
            with self.engine.begin() as c:
                c.execute(delete(workers).where(workers.c.id == self.id))
        except Exception:  # noqa: BLE001
            pass


def build_queue(engine: Engine) -> JobQueue:
    """UDI_REDIS_URL selects Redis; otherwise the SQL queue on the platform database."""
    url = os.environ.get("UDI_REDIS_URL")
    if url:
        import redis
        from udi.jobs import RedisQueue
        return RedisQueue(redis.Redis.from_url(url, decode_responses=True))
    from udi.jobs import SqlQueue
    return SqlQueue(engine)


def main() -> None:
    from udi.db import make_engine
    from udi.platform.secrets_store import EncryptedDbSecrets
    logging.basicConfig(level=os.environ.get("UDI_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    engine = make_engine(os.environ["UDI_DATABASE_URL"])
    w = Worker(build_queue(engine), engine, EncryptedDbSecrets(engine, os.environ["UDI_SECRETS_KEY"]),
               lease_s=float(os.environ.get("UDI_LEASE_SECONDS", "60")),
               poll_s=float(os.environ.get("UDI_POLL_SECONDS", "1")),
               max_attempts=int(os.environ.get("UDI_MAX_ATTEMPTS", "5")))
    w.install_signal_handlers()
    w.run_forever()


if __name__ == "__main__":
    main()

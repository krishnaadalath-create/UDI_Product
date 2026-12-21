"""Scheduler: turns due schedules into queued executions, safely.

Exactly-once firing across scheduler instances
  1. Claim: `UPDATE schedules SET next_run_at=<next> WHERE id=? AND next_run_at=<due>` (compare-and-swap). Only the
     instance whose UPDATE affects a row proceeds.
  2. The claim and a `schedule_runs` history row (outcome CLAIMED, UNIQUE(schedule, scheduled_for, origin)) are
     written in ONE transaction, so a crash can never lose or duplicate a fire silently.
  3. A CLAIMED row that never got an outcome (scheduler died between claim and start) is recovered on a later tick.

Misfire policy: a due time older than `misfire_grace_seconds` is recorded MISSED (never replayed as a burst) and the
schedule advances to its next future time. Every decision - fired, skipped (overlap / blackout / not deployed),
missed, error - is recorded in schedule_runs, so "why didn't it run?" always has an answer."""
from __future__ import annotations

import os
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import Engine, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from udi.engine.store import Store
from udi.jobs import JobQueue
from udi.notifications.service import notify, simple_payload
from udi.platform import models as m
from udi.platform.executions import StartError, retry_run, start_execution
from udi.platform.licence import LicenceBlock, LicenceConfig, check_capacity
from udi.platform.security import SecretsProvider
from udi.scheduling.timing import in_blackout, next_fire

log = logging.getLogger("udi.scheduler")
RECOVER_AFTER = timedelta(seconds=30)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Scheduler:
    def __init__(self, engine: Engine, queue: JobQueue, secrets: SecretsProvider, clock: Callable[[], datetime] = utcnow,
                 licence: LicenceConfig = LicenceConfig()):
        self.engine, self.queue, self.secrets, self.clock, self.licence = engine, queue, secrets, clock, licence
        self.store = Store(engine, create_tables=False)
        key = os.environ.get("UDI_AGENT_SIGNING_KEY")
        if key:  # schedules that start executions on a Secure Agent need the gateway in this process too
            from udi.agent.gateway import AgentGateway, set_gateway
            set_gateway(AgentGateway(engine, key))

    def _sweep_agent_runs(self) -> None:
        from udi.notifications.service import notify_execution_finished
        from udi.platform import agent_exec
        for rid in agent_exec.sweep(self.engine, self.store):
            notify_execution_finished(self.engine, self.store, rid)

    def _purge_files(self) -> None:
        """Retention: delete the bytes of uploaded files past their expiry (the metadata row stays, as EXPIRED)."""
        from sqlalchemy.orm import Session
        from udi.artifacts import get_store
        from udi.files import service as fsvc
        with Session(self.engine) as db:
            n = len(fsvc.purge_expired(db, get_store()))
            db.commit()
        if n:
            log.info("retention removed %d uploaded file(s)", n)

    def _purge_sessions(self, now: datetime, every_s: float = 600.0, keep_days: int = 7) -> int:
        """Housekeeping at most every `every_s`: delete sessions that expired or were revoked more than `keep_days` ago, and finished single-sign-on transients. Live sessions
        are never touched. (Without this the table grows by one row per sign-in, forever: found by the load test.)"""
        last = getattr(self, "_last_session_purge", None)
        if last is not None and (now - last).total_seconds() < every_s:
            return 0
        self._last_session_purge = now
        from sqlalchemy import delete, or_
        from udi.platform import sso as ssomod
        cutoff = now - timedelta(days=keep_days)
        with Session(self.engine) as db:
            n = db.execute(delete(m.AuthSession).where(or_(m.AuthSession.expires_at < cutoff, m.AuthSession.revoked_at < cutoff))).rowcount or 0
            ssomod.purge(db)
            db.commit()
        if n:
            log.info("housekeeping removed %d old session(s)", n)
        return n

    def _slot(self, db, org_id: str) -> None:
        try:
            check_capacity(db, org_id, self.licence, self.store)
        except LicenceBlock as e:
            raise StartError(e.code, e.message) from e

    # ------------------------------------------------------------------ main loop
    def run_forever(self, interval_s: float = 5.0, stop=None) -> None:
        log.info("scheduler started (tick every %.1fs)", interval_s)
        while not (stop and stop.is_set()):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one bad tick must not kill the scheduler
                log.exception("scheduler tick failed")
            if stop:
                stop.wait(interval_s)
            else:
                time.sleep(interval_s)

    def tick(self, now: datetime | None = None) -> dict:
        now = now or self.clock()
        try:
            self._sweep_agent_runs()  # fail agent-runs that stopped reporting (Retry resumes them from the agent's checkpoints)
        except Exception:  # noqa: BLE001 - housekeeping must never stop scheduling
            log.exception("agent run sweep failed")
        try:
            self._purge_files()
        except Exception:  # noqa: BLE001
            log.exception("file retention purge failed")
        try:
            self._purge_sessions(now)
        except Exception:  # noqa: BLE001
            log.exception("session housekeeping failed")
        stats = {"fired": 0, "skipped": 0, "missed": 0, "errors": 0, "retried": 0, "recovered": 0}
        with Session(self.engine) as db:
            due_ids = db.scalars(select(m.Schedule.id).where(m.Schedule.enabled.is_(True), m.Schedule.next_run_at <= now)
                                 .order_by(m.Schedule.next_run_at).limit(200)).all()
        for sid in due_ids:
            try:
                self._process_due(sid, now, stats)
            except Exception:  # noqa: BLE001
                log.exception("processing schedule %s failed", sid)
                stats["errors"] += 1
        self._recover_claimed(now, stats)
        self._process_retries(now, stats)
        return stats

    def _alert(self, s: m.Schedule, due: datetime, outcome: str, detail: str) -> None:
        """schedule.failure: the schedule could not do its job (missed / error / not deployed). Overlap and blackout
        skips are normal operation and are only recorded in history."""
        with Session(self.engine) as db:
            env, flow = db.get(m.Environment, s.environment_id), db.get(m.Flow, s.flow_id)
        if not env or not flow:
            return
        notify(self.engine, org_id=s.org_id, event="schedule.failure", env_code=env.code, flow_code=flow.code,
               dedupe_key=f"sched:{s.id}:{due.isoformat()}",
               payload=simple_payload("schedule.failure", "error", f"Schedule '{s.name}' {outcome.replace('_', ' ').lower()}: {flow.code} ({env.code})",
                                      [["Schedule", s.name], ["Integration", flow.code], ["Environment", env.code], ["Outcome", outcome],
                                       ["Due", due.isoformat() + "Z"]], [detail]))

    # ------------------------------------------------------------------ firing
    def _process_due(self, schedule_id: str, now: datetime, stats: dict) -> None:
        with Session(self.engine) as db:
            s = db.get(m.Schedule, schedule_id)
            if not s or not s.enabled or s.next_run_at is None or s.next_run_at > now:
                return
            due = s.next_run_at
            missed = (now - due).total_seconds() > s.misfire_grace_seconds
            nxt = next_fire(s.kind, s.spec, s.timezone, now, s.anchor)  # strictly in the future: no backlog replay
            # --- claim + history row in one transaction
            res = db.execute(update(m.Schedule).where(m.Schedule.id == s.id, m.Schedule.next_run_at == due,
                                                      m.Schedule.enabled.is_(True))
                             .values(next_run_at=nxt, last_run_at=now,
                                     enabled=True if nxt is not None else False))  # one-off calendars end themselves
            if res.rowcount != 1:
                db.rollback()
                return  # another scheduler instance claimed this fire
            hist = m.ScheduleRun(schedule_id=s.id, scheduled_for=due, origin="SCHEDULED", fired_at=now,
                                 outcome="MISSED" if missed else "CLAIMED",
                                 detail=f"due {due.isoformat()}Z but scheduler saw it {int((now - due).total_seconds())}s late "
                                        f"(grace {s.misfire_grace_seconds}s)" if missed else "")
            db.add(hist)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                return
            if missed:
                stats["missed"] += 1
                self._alert(s, due, "MISSED", hist.detail)
                return
            self._attempt_start(db, s, hist, now, due, stats)

    def _attempt_start(self, db: Session, s: m.Schedule, hist: m.ScheduleRun, now: datetime, due: datetime,
                       stats: dict) -> None:
        def finish(outcome: str, detail: str = "", run_id: str | None = None) -> None:
            hist.outcome, hist.detail, hist.run_id = outcome, detail, run_id
            if outcome != "TRIGGERED":
                hist.settled = True
            db.commit()

        if in_blackout(s.blackouts or [], due, s.timezone):
            stats["skipped"] += 1
            return finish("SKIPPED_BLACKOUT", "inside a blackout window")
        flow, env = db.get(m.Flow, s.flow_id), db.get(m.Environment, s.environment_id)
        if not flow or not env:
            stats["errors"] += 1
            return finish("ERROR", "flow or environment no longer exists")  # nothing to alert about: it is gone
        try:
            run_id = start_execution(db, store=self.store, secrets=self.secrets,
                                     enqueue=lambda rid: self.queue.enqueue({"run_id": rid, "targets": None}),
                                     org_id=s.org_id, flow=flow, env=env, version=s.pinned_version, licence=self.licence,
                                     source="schedule", source_ref=s.id)
        except StartError as e:
            outcome = {"ALREADY_RUNNING": "SKIPPED_OVERLAP", "NOT_DEPLOYED": "SKIPPED_NOT_DEPLOYED"}.get(e.code, "ERROR")
            stats["skipped" if outcome.startswith("SKIPPED") else "errors"] += 1
            finish(outcome, e.message)
            if outcome != "SKIPPED_OVERLAP":
                self._alert(s, due, outcome, e.message)
            return
        stats["fired"] += 1
        finish("TRIGGERED", "", run_id)

    def _recover_claimed(self, now: datetime, stats: dict) -> None:
        """A scheduler died after claiming but before starting. The fire is still owed: start it now."""
        with Session(self.engine) as db:
            rows = db.scalars(select(m.ScheduleRun).where(m.ScheduleRun.outcome == "CLAIMED",
                                                          m.ScheduleRun.fired_at <= now - RECOVER_AFTER)).all()
            for h in rows:
                s = db.get(m.Schedule, h.schedule_id)
                if not s:
                    h.outcome, h.settled = "ERROR", True
                    db.commit()
                    continue
                self._attempt_start(db, s, h, now, h.scheduled_for, stats)
                stats["recovered"] += 1

    # ------------------------------------------------------------------ retry policy
    def _process_retries(self, now: datetime, stats: dict) -> None:
        with Session(self.engine) as db:
            rows = db.scalars(select(m.ScheduleRun).where(m.ScheduleRun.outcome == "TRIGGERED",
                                                          m.ScheduleRun.settled.is_(False))).all()
            for h in rows:
                s = db.get(m.Schedule, h.schedule_id)
                run = self.store.run_info(h.run_id) if h.run_id else None
                if not run:
                    h.settled, h.final_status = True, "UNKNOWN"
                    db.commit()
                    continue
                status = run["status"]
                if status in ("SUCCEEDED", "CANCELLED"):
                    h.settled, h.final_status = True, status
                elif status in ("FAILED", "PARTIAL_SUCCESS"):
                    cfg = (s.retry if s else None) or {}
                    if not s or h.retries_used >= int(cfg.get("max_retries", 0)):
                        h.settled, h.final_status = True, status
                    else:
                        fin = run["finished_at"] or now
                        if now >= fin + timedelta(seconds=int(cfg.get("delay_seconds", 0))):
                            env = db.get(m.Environment, s.environment_id)
                            try:
                                retry_run(self.store, lambda rid, t: self.queue.enqueue({"run_id": rid, "targets": t}),
                                          org_id=s.org_id, run_id=h.run_id, env_code=env.code, check=lambda: self._slot(db, s.org_id))
                                h.retries_used += 1
                                h.last_retry_at = now
                                h.detail = f"retry {h.retries_used}/{cfg.get('max_retries')} queued after {status}"
                                stats["retried"] += 1
                            except StartError as e:
                                if e.code in ("ALREADY_RUNNING", "LICENCE_LIMIT"):
                                    continue  # try again next tick (a slot may free up)
                                h.settled, h.final_status, h.detail = True, status, f"retry impossible: {e.message}"
                db.commit()

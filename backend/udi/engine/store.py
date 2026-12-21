"""Durable execution state (SQLAlchemy). SQLite for dev/tests; same schema targets PostgreSQL."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import (Index, Column, DateTime, Integer, MetaData, String, Table, Text, create_engine, func,
                        select, update, insert, delete)

md = MetaData()
runs = Table("execution_runs", md,
             Column("id", String, primary_key=True), Column("flow_code", String), Column("flow_version", Integer),
             Column("flow_json", Text), Column("status", String), Column("started_at", DateTime),
             Column("finished_at", DateTime), Column("environment_code", String), Column("flow_version_id", String),
             Column("triggered_by", String), Column("org_id", String, index=True),
             Column("control", String), Column("error", Text),
             # Whole-execution-on-agent: which Secure Agent runs this execution (NULL = a control-plane worker) and when it last reported.
             Column("agent_id", String), Column("last_report_at", DateTime),
             Index("ix_execution_runs_org_started", "org_id", "started_at"))  # "newest runs of this organisation" without sorting all of them
target_runs = Table("execution_target_runs", md,
                    Column("run_id", String, primary_key=True), Column("target_id", String, primary_key=True),
                    Column("status", String), Column("records_written", Integer, default=0),
                    Column("records_failed", Integer, default=0), Column("attempts", Integer, default=0),
                    Column("error", Text))
checkpoints = Table("execution_checkpoints", md,
                    Column("run_id", String, primary_key=True), Column("target_id", String, primary_key=True),
                    Column("chunk_seq", Integer, primary_key=True), Column("records_read", Integer),
                    Column("records_written", Integer), Column("records_failed", Integer),
                    Column("committed_at", DateTime))
errors = Table("error_records", md,
               Column("id", String, primary_key=True), Column("run_id", String), Column("target_id", String),
               Column("node_id", String), Column("chunk_seq", Integer), Column("record_key", String),
               Column("field", String), Column("code", String), Column("severity", String),
               Column("message", Text), Column("payload", Text))


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Store:
    def __init__(self, url_or_engine="sqlite://", create_tables: bool = True):
        self.engine = create_engine(url_or_engine, future=True) if isinstance(url_or_engine, str) \
            else url_or_engine
        if create_tables:  # production schemas come from Alembic
            md.create_all(self.engine)

    def create_run(self, flow_code: str, version: int, flow_json: str, target_ids: list[str],
                   environment_code: str | None = None, flow_version_id: str | None = None,
                   triggered_by: str | None = None, org_id: str | None = None,
                   status: str = "RUNNING", run_id: str | None = None, agent_id: str | None = None) -> str:
        rid = run_id or str(uuid.uuid4())  # an agent creates its local copy under the control plane's run id
        with self.engine.begin() as c:
            c.execute(insert(runs).values(id=rid, flow_code=flow_code, flow_version=version,
                                          flow_json=flow_json, status=status, started_at=_now(),
                                          environment_code=environment_code, flow_version_id=flow_version_id,
                                          triggered_by=triggered_by, org_id=org_id, agent_id=agent_id))
            for t in target_ids:
                c.execute(insert(target_runs).values(run_id=rid, target_id=t, status="PENDING", attempts=0,
                                                     records_written=0, records_failed=0))
        return rid

    def run_info(self, run_id: str) -> dict | None:
        with self.engine.begin() as c:
            r = c.execute(select(runs).where(runs.c.id == run_id)).mappings().first()
        return dict(r) if r else None

    def list_runs(self, org_id: str, limit: int = 100) -> list[dict]:
        with self.engine.begin() as c:
            # never `select(runs)`: that drags every run's whole flow definition (flow_json) into a list page
            rows = c.execute(select(runs.c.id, runs.c.flow_code, runs.c.flow_version, runs.c.status, runs.c.environment_code, runs.c.started_at, runs.c.finished_at,
                                    runs.c.agent_id).where(runs.c.org_id == org_id).order_by(runs.c.started_at.desc()).limit(limit)).mappings().all()
        return [dict(r) for r in rows]

    def runs_since(self, org_id: str, since: datetime, env_codes: list[str], cap: int = 5000) -> tuple[list[dict], bool]:
        """Runs started at/after `since` in the given environments (newest first), plus whether `cap` cut the list short.
        Never selects flow_json."""
        if not env_codes:
            return [], False
        cols = [runs.c.id, runs.c.flow_code, runs.c.flow_version, runs.c.status, runs.c.environment_code,
                runs.c.started_at, runs.c.finished_at, runs.c.error]
        with self.engine.begin() as c:
            rows = c.execute(select(*cols).where(runs.c.org_id == org_id, runs.c.started_at >= since,
                                                 runs.c.environment_code.in_(env_codes))
                             .order_by(runs.c.started_at.desc()).limit(cap + 1)).mappings().all()
        return [dict(r) for r in rows[:cap]], len(rows) > cap

    def target_errors(self, run_ids: list[str]) -> dict[str, str]:
        """First non-empty target error per run (a run's own `error` is often empty when only a target failed)."""
        if not run_ids:
            return {}
        with self.engine.begin() as c:
            rows = c.execute(select(target_runs.c.run_id, target_runs.c.error)
                             .where(target_runs.c.run_id.in_(run_ids), target_runs.c.error.is_not(None), target_runs.c.error != "")).all()
        out: dict[str, str] = {}
        for rid, e in rows:
            out.setdefault(rid, e)
        return out

    def has_success(self, org_id: str, flow_code: str, version: int, env_code: str) -> bool:
        """Did THIS version run to SUCCEEDED in that environment at least once?"""
        with self.engine.begin() as c:
            return bool(c.execute(select(func.count()).select_from(runs).where(
                runs.c.org_id == org_id, runs.c.flow_code == flow_code, runs.c.flow_version == version,
                runs.c.environment_code == env_code, runs.c.status == "SUCCEEDED")).scalar_one())

    def count_slots(self, org_id: str) -> int:
        """Runs holding or waiting for a worker slot (QUEUED + RUNNING). PAUSED runs hold no worker."""
        with self.engine.begin() as c:
            return int(c.execute(select(func.count()).select_from(runs).where(
                runs.c.org_id == org_id, runs.c.status.in_(("QUEUED", "RUNNING")))).scalar_one())

    def active_runs(self, org_id: str, env_codes: list[str]) -> list[dict]:
        if not env_codes:
            return []
        with self.engine.begin() as c:
            rows = c.execute(select(runs.c.id, runs.c.status, runs.c.started_at)
                             .where(runs.c.org_id == org_id, runs.c.status.in_(self.ACTIVE),
                                    runs.c.environment_code.in_(env_codes))).mappings().all()
        return [dict(r) for r in rows]

    def record_totals(self, org_id: str, since: datetime, env_codes: list[str]) -> dict:
        if not env_codes:
            return {"written": 0, "failed": 0}
        with self.engine.begin() as c:
            r = c.execute(select(func.coalesce(func.sum(target_runs.c.records_written), 0),
                                 func.coalesce(func.sum(target_runs.c.records_failed), 0))
                          .select_from(target_runs.join(runs, runs.c.id == target_runs.c.run_id))
                          .where(runs.c.org_id == org_id, runs.c.started_at >= since,
                                 runs.c.environment_code.in_(env_codes))).one()
        return {"written": int(r[0]), "failed": int(r[1])}

    def flow_json(self, run_id: str) -> str:
        with self.engine.begin() as c:
            return c.execute(select(runs.c.flow_json).where(runs.c.id == run_id)).scalar_one()

    ACTIVE = ("QUEUED", "RUNNING", "PAUSED")

    def set_run_status(self, run_id: str, status: str, error: str | None = None) -> None:
        vals = dict(status=status, finished_at=None if status in ("RUNNING", "QUEUED", "PAUSED") else _now())
        if status == "QUEUED":
            vals["last_report_at"] = None  # (re)queued: not handed to an agent yet, so agent-silence rules must not apply
        if error is not None:
            vals["error"] = error
        with self.engine.begin() as c:
            c.execute(update(runs).where(runs.c.id == run_id).values(**vals))

    def set_control(self, run_id: str, control: str | None) -> None:
        with self.engine.begin() as c:
            c.execute(update(runs).where(runs.c.id == run_id).values(control=control))

    def control(self, run_id: str) -> str | None:
        with self.engine.begin() as c:
            return c.execute(select(runs.c.control).where(runs.c.id == run_id)).scalar()

    def active_run(self, org_id: str, flow_code: str, environment_code: str) -> str | None:
        with self.engine.begin() as c:
            return c.execute(select(runs.c.id).where(
                (runs.c.org_id == org_id) & (runs.c.flow_code == flow_code) &
                (runs.c.environment_code == environment_code) & runs.c.status.in_(self.ACTIVE)).limit(1)).scalar()

    def mark_unfinished_targets(self, run_id: str, status: str, error: str | None = None) -> None:
        """Targets that are not SUCCEEDED/FAILED yet (PENDING/RUNNING/PAUSED) -> status. Succeeded targets are kept."""
        with self.engine.begin() as c:
            c.execute(update(target_runs).where((target_runs.c.run_id == run_id) &
                                                target_runs.c.status.in_(("PENDING", "RUNNING", "PAUSED", "SKIPPED")))
                      .values(status=status, error=error))

    def run_status(self, run_id: str) -> str:
        with self.engine.begin() as c:
            return c.execute(select(runs.c.status).where(runs.c.id == run_id)).scalar_one()

    def target_status(self, run_id: str) -> dict[str, dict]:
        with self.engine.begin() as c:
            rows = c.execute(select(target_runs).where(target_runs.c.run_id == run_id)).mappings().all()
        return {r["target_id"]: dict(r) for r in rows}

    def set_target(self, run_id: str, target_id: str, **vals) -> None:
        with self.engine.begin() as c:
            c.execute(update(target_runs).where((target_runs.c.run_id == run_id) &
                                                (target_runs.c.target_id == target_id)).values(**vals))

    AGENT_KEY = "(on the agent)"

    def replace_agent_error_summary(self, run_id: str, rows: list[dict]) -> None:
        """Whole-execution-on-agent: the control plane keeps only COUNTS per (target, node, code). The records themselves, their keys, messages and
        payloads stay on the agent. Re-reporting replaces the previous summary."""
        with self.engine.begin() as c:
            c.execute(delete(errors).where((errors.c.run_id == run_id) & (errors.c.record_key == self.AGENT_KEY)))
            for r in rows:
                c.execute(insert(errors).values(
                    id=str(uuid.uuid4()), run_id=run_id, target_id=r["target"], node_id=r["node"], chunk_seq=0, record_key=self.AGENT_KEY, field=None,
                    code=r["code"], severity=r["severity"], payload=None,
                    message=f"{r['count']} record(s) rejected. The records and their details stay on the agent (python -m udi.agent errors {run_id})."))

    def touch_report(self, run_id: str, when: datetime | None = None) -> None:
        with self.engine.begin() as c:
            c.execute(update(runs).where(runs.c.id == run_id).values(last_report_at=when or _now()))

    def bump_attempt(self, run_id: str, target_id: str) -> None:
        with self.engine.begin() as c:
            c.execute(update(target_runs).where((target_runs.c.run_id == run_id) &
                                                (target_runs.c.target_id == target_id))
                      .values(attempts=target_runs.c.attempts + 1, status="RUNNING", error=None))

    def commit_chunk(self, run_id, target_id, seq, read, written, failed, errs: list[dict]) -> None:
        """Checkpoint + chunk errors + counters committed atomically, AFTER target write confirmed."""
        with self.engine.begin() as c:
            c.execute(insert(checkpoints).values(run_id=run_id, target_id=target_id, chunk_seq=seq,
                                                 records_read=read, records_written=written,
                                                 records_failed=failed, committed_at=_now()))
            for e in errs:
                c.execute(insert(errors).values(id=str(uuid.uuid4()), run_id=run_id, target_id=target_id,
                                                chunk_seq=seq, **{k: e.get(k) for k in
                                                ("node_id", "record_key", "field", "code", "severity", "message")},
                                                payload=json.dumps(e.get("payload"), default=str)))
            c.execute(update(target_runs).where((target_runs.c.run_id == run_id) &
                                                (target_runs.c.target_id == target_id))
                      .values(records_written=target_runs.c.records_written + written,
                              records_failed=target_runs.c.records_failed + failed))

    def last_checkpoint(self, run_id: str, target_id: str) -> int:
        """Highest committed chunk sequence, or -1."""
        with self.engine.begin() as c:
            v = c.execute(select(func.max(checkpoints.c.chunk_seq)).where(
                (checkpoints.c.run_id == run_id) & (checkpoints.c.target_id == target_id))).scalar()
        return -1 if v is None else v

    def errors_for(self, run_id: str, target_id: str | None = None) -> list[dict]:
        q = select(errors).where(errors.c.run_id == run_id)
        if target_id:
            q = q.where(errors.c.target_id == target_id)
        with self.engine.begin() as c:
            return [dict(r) for r in c.execute(q).mappings().all()]

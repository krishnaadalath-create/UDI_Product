"""Whole execution on a Secure Agent (control-plane side). Decisions #69-73.

The engine runs INSIDE the customer's network, on the agent, against the immutable flow version. Row data never reaches the control
plane: it sends a signed instruction (flow, connection settings, secret NAMES), and receives signed progress reports that contain only
statuses, counts and error codes. Opt-in per environment by an administrator AND by the agent's own local configuration.

Flow of one run
  start/retry/resume -> run row (agent_id set) -> queue -> worker `hand_off()` -> signed `run_flow` instruction -> agent accepts after its
  LOCAL policy approves every connection -> agent runs the engine with local checkpoints -> signed `run-report`s update the run row here
  (and return any pause/cancel request) -> a stale run is failed by `sweep()`; Retry resumes it from the agent's local checkpoints."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from udi.engine.store import Store, runs
from udi.notifications.safety import redact
from udi.platform import models as m
from udi.platform import promotion as promo

RUN_STATUSES = {"QUEUED", "RUNNING", "PAUSED", "SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED"}
TARGET_STATUSES = {"PENDING", "RUNNING", "PAUSED", "SUCCEEDED", "FAILED", "SKIPPED", "CANCELLED"}
TERMINAL = ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED")
DEFAULT_STALE_SECONDS = 180.0
MIN_EXEC_VERSION = (1, 1, 0)  # the first agent release that understands `run_flow`


class AgentExecError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def agent_for(env: m.Environment) -> str | None:
    """The agent that runs this environment's executions, or None (control-plane workers)."""
    return ((env.execution_policy or {}).get("agent_execution") or {}).get("agent_id") or None


def ensure_capable(agent: m.SecureAgent) -> None:
    from udi.agent.gateway import version_tuple
    if version_tuple(agent.version) < MIN_EXEC_VERSION:
        raise AgentExecError("AGENT_OUTDATED", f"Secure Agent '{agent.name}' runs version {agent.version or '?'}; whole executions need 1.1.0 or newer. Upgrade the agent.")


def plan(db: Session, org_id: str, env: m.Environment, definition: dict, agent_id: str) -> dict[str, dict]:
    """The connections an agent-run needs, as the agent will receive them: type, NON-secret settings and secret NAMES. A connection whose
    credentials are stored in the control plane cannot be used: the control plane never ships a secret to anyone."""
    out: dict[str, dict] = {}
    for code in promo.connection_codes(definition):
        c = db.scalar(select(m.Connection).where(m.Connection.org_id == org_id, m.Connection.code == code))
        if not c:
            raise AgentExecError("CONNECTION_NOT_DEFINED", f"connection '{code}' does not exist")
        cfg = db.scalar(select(m.ConnectionEnvConfig).where(m.ConnectionEnvConfig.connection_id == c.id, m.ConnectionEnvConfig.environment_id == env.id))
        if not cfg:
            raise AgentExecError("CONNECTION_NOT_CONFIGURED", f"connection '{code}' is not configured for {env.code}")
        if c.connector_type == "managed_files":
            raise AgentExecError("AGENT_EXEC_MANAGED_FILES", f"connection '{code}' reads files uploaded to UDI, which an agent cannot reach; use a file connector (csv, json, excel, sftp) on the agent instead")
        if cfg.secret_ref:
            raise AgentExecError("AGENT_EXEC_SECRETS", f"connection '{code}' keeps its credentials in the control plane; for executions on an agent configure it with "
                                                       "secret references that the agent resolves locally")
        if cfg.agent_id and cfg.agent_id != agent_id:
            raise AgentExecError("AGENT_EXEC_MISMATCH", f"connection '{code}' is bound to a different Secure Agent than the one that runs {env.code}")
        out[code] = {"ctype": c.connector_type, "settings": {k: v for k, v in (cfg.settings or {}).items() if not str(k).startswith("_")},
                     "secret_refs": dict(cfg.secret_refs or {})}
    return out


def build_instruction(*, store: Store, run: dict, plan_: dict, targets: list[str] | None, report_seconds: float = 2.0) -> dict:
    """Arguments of the signed `run_flow` instruction. The flow is the exact definition stored with the run at prepare time."""
    import json
    return {"run_id": run["id"], "org_id": run["org_id"], "environment": run["environment_code"], "flow": json.loads(store.flow_json(run["id"])),
            "connections": plan_, "targets": targets, "control": store.control(run["id"]), "report_seconds": report_seconds}


def hand_off(gateway, store: Store, run: dict, plan_: dict, targets: list[str] | None, *, timeout: float = 30.0) -> dict:
    """Ask the agent to run (or resume) the execution. Returns once the agent ACCEPTED it (its local policy approved every connection)
    or raises a ConnectorError (offline, revoked, policy denied, busy...). The run itself continues on the agent."""
    args = build_instruction(store=store, run=run, plan_=plan_, targets=targets)
    res = gateway.call(run["agent_id"], run["org_id"], "run_flow", "flow", {}, {}, args, timeout=timeout, destination=f"run:{run['id'][:8]}")
    store.touch_report(run["id"])  # from now on silence is meaningful: the sweeper may fail this run if the agent stops reporting
    return res or {}


def _safe(text: str | None, n: int = 300) -> str | None:
    return redact(text, n) if text else None


def apply_report(store: Store, run: dict, body: dict) -> dict:
    """Update the control-plane run from a signed agent report. Counters, statuses and error CODES only. Returns {accepted, control, started, finished}."""
    status = str(body.get("status", ""))
    if status not in RUN_STATUSES:
        raise AgentExecError("INVALID_REPORT", "unknown run status")
    cur = store.run_info(run["id"])
    if cur["status"] in TERMINAL:  # the control plane already settled this run (cancelled while paused, swept as lost, ...): late reports change nothing
        return {"accepted": False, "control": None, "started": False, "finished": False}
    known = store.target_status(run["id"])
    for tid, t in (body.get("targets") or {}).items():
        if tid not in known or str(t.get("status")) not in TARGET_STATUSES:
            continue
        store.set_target(run["id"], tid, status=str(t["status"]), records_written=max(0, int(t.get("records_written", 0))),
                         records_failed=max(0, int(t.get("records_failed", 0))), attempts=max(0, int(t.get("attempts", 0))), error=_safe(t.get("error")))
    rows = []
    for e in (body.get("errors") or [])[:200]:  # counts per (target, node, code): never a record, a key or a message from the data
        if e.get("target") in known:
            rows.append({"target": e["target"], "node": str(e.get("node", ""))[:100], "code": str(e.get("code", ""))[:64], "count": max(0, int(e.get("count", 0))),
                         "severity": "error" if e.get("severity") == "error" else "warning"})
    store.replace_agent_error_summary(run["id"], rows)
    started = cur["status"] == "QUEUED" and status == "RUNNING"
    finished = status in ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS")
    store.set_run_status(run["id"], status, error=_safe(body.get("error")) if status in TERMINAL else None)
    if status == "CANCELLED":
        store.set_control(run["id"], None)
    store.touch_report(run["id"])
    return {"accepted": True, "control": store.control(run["id"]), "started": started, "finished": finished}


def sweep(engine, store: Store, *, stale_seconds: float = DEFAULT_STALE_SECONDS, now: datetime | None = None, run_id: str | None = None) -> list[str]:
    """Fail agent runs that stopped reporting (agent crashed, was stopped, or lost its network) so they do not hang as RUNNING forever.
    Nothing is lost: Retry re-sends the run and the agent resumes from its LOCAL checkpoints. Returns the ids failed here."""
    now = now or utcnow()
    cutoff = now - timedelta(seconds=stale_seconds)
    q = select(runs.c.id, runs.c.org_id, runs.c.agent_id).where(runs.c.agent_id.is_not(None), runs.c.status.in_(("RUNNING", "QUEUED")),
                                                                runs.c.last_report_at.is_not(None), runs.c.last_report_at < cutoff)
    if run_id:
        q = q.where(runs.c.id == run_id)
    with engine.begin() as c:
        rows = c.execute(q).all()
    failed: list[str] = []
    for rid, _org, agent in rows:
        msg = (f"AGENT_LOST: the Secure Agent stopped reporting progress for over {int(stale_seconds)}s. Nothing is lost: use Retry to continue "
               "from the agent's last committed checkpoint.")
        with engine.begin() as c:
            n = c.execute(update(runs).where(runs.c.id == rid, runs.c.status.in_(("RUNNING", "QUEUED")), runs.c.last_report_at < cutoff)
                          .values(status="FAILED", error=msg, finished_at=now)).rowcount
        if n:
            store.mark_unfinished_targets(rid, "FAILED", "the agent stopped reporting")
            failed.append(rid)
    return failed

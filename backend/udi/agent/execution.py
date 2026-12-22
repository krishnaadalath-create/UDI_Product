"""Whole execution on the agent: the REAL engine runs here, inside the customer's network.

What the control plane gets: statuses, counters and error CODES with counts. What it never gets: rows, record keys, record error messages
or payloads, secrets. Those stay in this agent's local run database (`agent_runs.db`) and artifact directory; `python -m udi.agent errors
<run_id>` shows the rejected records locally.

Consent is local: nothing runs unless agent.json says `"allow_execution": true`, every connection of the flow is checked against this agent's
policy (types, hosts, directories) BEFORE any secret is read or the run is accepted, and credentials are resolved from this agent's own store.
The run keeps local checkpoints, so after a crash or a stop the control plane's Retry resumes it from the last committed chunk (the engine's
per-chunk idempotency keys prevent duplicate writes)."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import Counter

from udi.agent.policy import PolicyDenied
from udi.engine.executor import Executor, FlowInvalid
from udi.engine.graph import Flow, validate_flow
from udi.engine.store import Store
from udi.sdk import ConnectionConfig, ConnectorError, ConnectorRegistry
from udi.connectors.database import spec as dbfiles
from udi.sdk.egress import policy_context

log = logging.getLogger("udi.agent")
_ID = re.compile(r"^[A-Za-z0-9\-]{8,64}$")
FINAL = ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED")


class RunManager:
    def __init__(self, rt) -> None:
        self.rt = rt
        c = rt.cfg
        self.enabled = bool(c.get("allow_execution", False))
        self.capacity = max(1, int(c.get("max_parallel_runs", 2)))
        self.report_messages = bool(c.get("report_error_messages", False))
        base = os.path.dirname(os.path.abspath(str(c.get("private_key_file") or "agent.key")))
        self.db_path = str(c.get("run_db") or os.path.join(base, "agent_runs.db"))
        self.artifact_dir = str(c.get("artifact_dir") or os.path.join(base, "agent_artifacts"))
        self._active: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self._store: Store | None = None

    # ------------------------------------------------------------------ plumbing
    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(f"sqlite:///{self.db_path}")
            os.environ.setdefault("UDI_ARTIFACT_DIR", self.artifact_dir)  # Fusion files/results stay on this machine too
        return self._store

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def info(self) -> dict:
        return {"allow_execution": self.enabled, "active_runs": self.active_count(), "run_capacity": self.capacity, "reports_error_messages": self.report_messages}

    # ------------------------------------------------------------------ accept
    def accept(self, ins: dict) -> dict:
        """Called with an instruction whose signature, addressee, expiry and replay checks have ALREADY passed."""
        if not self.enabled:
            raise PolicyDenied("this agent is not configured to run whole executions (set \"allow_execution\": true in agent.json)")
        a = ins.get("args") or {}
        run_id = str(a.get("run_id", ""))
        if not _ID.match(run_id):
            raise ConnectorError("the run id is invalid", "INVALID_RUN", False)
        with self._lock:
            if run_id in self._active:
                return {"accepted": True, "already": True}  # a redelivered instruction for a run that is already going
            if len(self._active) >= self.capacity:
                raise ConnectorError(f"this agent is already running {self.capacity} execution(s)", "AGENT_BUSY", True)
        conns = a.get("connections") or {}
        org = str(a.get("org_id", ""))
        resolved: dict[str, tuple[str, dict]] = {}
        from udi.agent.runtime import _real_types
        types = _real_types()
        for code, c in conns.items():
            ctype = str(c.get("ctype", ""))
            if ctype not in types:
                raise PolicyDenied(f"connector type '{ctype}' is not available on this agent")
            settings = {k: v for k, v in (c.get("settings") or {}).items() if not str(k).startswith("_")}
            self.rt.policy.check(ctype, settings)  # LOCAL policy, for EVERY connection, before any secret is read
            resolved[code] = (ctype, {**settings, **self.rt.secrets.resolve(c.get("secret_refs") or {}), "_org_id": org})
        flow = Flow.model_validate(a["flow"])
        reg = self._registry(resolved, types)
        try:
            problems = validate_flow(flow, reg)
        except Exception as e:  # noqa: BLE001
            raise ConnectorError(f"the flow cannot be checked on this agent: {type(e).__name__}", "INVALID_FLOW", False) from e
        if problems:
            raise ConnectorError("the flow is not valid on this agent: " + "; ".join(problems)[:300], "INVALID_FLOW", False)
        t = threading.Thread(target=self._run, args=(run_id, flow, resolved, types, a), daemon=True, name=f"run-{run_id[:8]}")
        with self._lock:
            self._active[run_id] = t
        t.start()
        return {"accepted": True, "already": False}

    @staticmethod
    def _registry(resolved: dict, types: dict) -> ConnectorRegistry:
        reg = ConnectorRegistry()
        for name, cls in types.items():
            reg.register_type(name, cls)
        for code, (ctype, settings) in resolved.items():
            reg.register_connection(code, ConnectionConfig(connector_type=ctype, settings=settings))
        return reg

    # ------------------------------------------------------------------ the run
    def _run(self, run_id: str, flow: Flow, resolved: dict, types: dict, a: dict) -> None:
        store, done = self.store, threading.Event()
        reporter = threading.Thread(target=self._report_loop, args=(run_id, done, float(self.rt.cfg.get("report_seconds") or a.get("report_seconds") or 2.0)), daemon=True, name=f"report-{run_id[:8]}")
        try:
            if not store.run_info(run_id):
                store.create_run(flow.code, flow.version, flow.model_dump_json(), [t.id for t in flow.targets()], status="QUEUED",
                                 environment_code=a.get("environment"), org_id=a.get("org_id"), run_id=run_id)
            store.set_control(run_id, a.get("control") if a.get("control") in ("PAUSE", "CANCEL") else None)
            reporter.start()
            ex = Executor(self._registry(resolved, types), store, should_stop=self.rt._stop.is_set)
            with policy_context(self.rt.policy.egress_policy()), dbfiles.file_dirs_context(self.rt.policy.allowed_dirs):
                ex.execute(run_id, a.get("targets"))
        except FlowInvalid as e:
            self._fail(run_id, f"FlowInvalid: {e}")
        except BaseException as e:  # noqa: BLE001 - recorded locally and reported as a code, never silent
            log.exception("run %s crashed", run_id)
            self._fail(run_id, f"{type(e).__name__}: {e}")
        finally:
            done.set()
            if reporter.is_alive():
                reporter.join(timeout=60)
            else:
                self._report(run_id, final=True)
            with self._lock:
                self._active.pop(run_id, None)
            log.info("run finished", extra={"fields": {"run": run_id, "status": (store.run_info(run_id) or {}).get("status")}})

    def _fail(self, run_id: str, message: str) -> None:
        self.store.set_run_status(run_id, "FAILED", error=message[:300])
        self.store.mark_unfinished_targets(run_id, "FAILED", message[:300])

    # ------------------------------------------------------------------ reporting (signed, codes and counts only)
    def _safe(self, text: str | None) -> str | None:
        if not text:
            return None
        if self.report_messages:
            return text[:200]
        head = text.split(":", 1)[0].strip()  # the exception class / code only: driver messages can echo values from the data
        return head[:80] if re.match(r"^[A-Za-z_][A-Za-z0-9_.]*$", head) else "error"

    def build_report(self, run_id: str) -> dict | None:
        info = self.store.run_info(run_id)
        if not info:
            return None
        errs = Counter((e["target_id"], e["node_id"] or "", e["code"] or "", e["severity"] or "error") for e in self.store.errors_for(run_id))
        return {"run_id": run_id, "status": info["status"], "error": self._safe(info.get("error")),
                "targets": {tid: {"status": t["status"], "records_written": t["records_written"], "records_failed": t["records_failed"], "attempts": t["attempts"],
                                  "error": self._safe(t.get("error"))} for tid, t in self.store.target_status(run_id).items()},
                "errors": [{"target": k[0], "node": k[1], "code": k[2], "severity": k[3], "count": n} for k, n in sorted(errs.items())]}

    def _report(self, run_id: str, final: bool = False) -> bool:
        rep = self.build_report(run_id)
        if not rep or rep["status"] == "QUEUED":  # not started yet, or handed back by a stopping agent: nothing true to say
            return True
        for attempt in range(5 if final else 1):
            try:
                r = self.rt._post("/api/v1/agent/run-report", rep, timeout=30)
                if r.status_code in (401, 403):
                    self.rt._auth_failure(r)
                if r.status_code == 200:
                    ctl = r.json().get("control")
                    if ctl in ("PAUSE", "CANCEL") and self.store.control(run_id) != ctl:
                        self.store.set_control(run_id, ctl)  # the engine honours it at the next chunk boundary
                    return True
                if r.status_code == 404:
                    return True  # the control plane does not know this run (deleted): stop reporting
            except Exception as e:  # noqa: BLE001
                log.warning("run report failed", extra={"fields": {"run": run_id, "error": type(e).__name__}})
            if final:
                time.sleep(min(2.0 * (attempt + 1), 8.0))
        return False

    def _report_loop(self, run_id: str, done: threading.Event, every: float) -> None:
        while not done.wait(max(0.5, every)):
            self._report(run_id)
        self._report(run_id, final=True)  # the final state, retried a few times


def local_runs(db_path: str) -> list[dict]:
    """The runs this agent holds locally (newest first)."""
    from sqlalchemy import select
    from udi.engine.store import runs
    st = Store(f"sqlite:///{db_path}")
    with st.engine.begin() as c:
        rows = c.execute(select(runs).order_by(runs.c.started_at.desc()).limit(100)).mappings().all()
    return [{"id": r["id"], "flow": r["flow_code"], "version": r["flow_version"], "status": r["status"], "environment": r["environment_code"], "started": str(r["started_at"])} for r in rows]


def local_errors(db_path: str, run_id: str) -> list[dict]:
    """The rejected records of a run, WITH their details. Only ever shown on this machine."""
    return Store(f"sqlite:///{db_path}").errors_for(run_id)

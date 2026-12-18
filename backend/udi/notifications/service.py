"""Notification outbox + dispatcher.

Producers (worker, scheduler, API, health monitor) call `notify(...)`, which writes PENDING rows to
`notification_history` (one per matching channel) and NEVER raises or blocks the caller: a broken mail server can
not slow or fail an execution. The Dispatcher (`python -m udi.notifier`) delivers them.

Guarantees
  * Idempotent: UNIQUE(channel, dedupe_key) - the same event cannot be recorded twice (e.g. job redelivery).
  * Flood control: failure-class events are throttled per channel + flow + environment; suppressed events are still
    recorded (status SUPPRESSED) so nothing disappears silently.
  * Delivery: leased claim (CAS), exponential backoff, permanent-vs-transient classification, abandon after
    MAX_ATTEMPTS. A crashed dispatcher's lease expires and the row is retried.
  * Payloads hold run metadata only - never row data - and error text is redacted."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import Engine, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from udi.engine.store import Store
from udi.jobs import workers as workers_table
from udi.notifications import channels
from udi.notifications.catalog import BACKOFF_SECONDS, EVENTS, FAILURE_EVENTS, MAX_ATTEMPTS
from udi.notifications.safety import redact
from udi.platform import models as m
from udi.platform.security import SecretsProvider

log = logging.getLogger("udi.notifier")
LEASE = timedelta(seconds=120)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------- emission
def emit(db: Session, *, org_id: str, event: str, env_code: str | None, flow_code: str | None, payload: dict,
         dedupe_key: str, now: datetime | None = None) -> int:
    """Record the event for every enabled channel that subscribes to it. Does not commit. Returns rows created."""
    if event not in EVENTS:
        raise ValueError(f"unknown notification event '{event}'")
    now = now or utcnow()
    n = 0
    tkey = f"{event}:{env_code or '-'}:{flow_code or '-'}"
    for cfg in db.scalars(select(m.NotificationConfig).where(m.NotificationConfig.org_id == org_id,
                                                             m.NotificationConfig.enabled.is_(True))):
        if event not in (cfg.events or []):
            continue
        if cfg.environments and env_code not in cfg.environments:
            continue
        if cfg.flows and flow_code not in cfg.flows:
            continue
        suppressed = False
        if event in FAILURE_EVENTS and cfg.throttle_seconds > 0:
            recent = db.scalar(select(m.NotificationHistory.id).where(
                m.NotificationHistory.config_id == cfg.id, m.NotificationHistory.throttle_key == tkey,
                m.NotificationHistory.status != "SUPPRESSED",
                m.NotificationHistory.created_at > now - timedelta(seconds=cfg.throttle_seconds)).limit(1))
            suppressed = recent is not None
        row = m.NotificationHistory(config_id=cfg.id, org_id=org_id, event=event, dedupe_key=dedupe_key, throttle_key=tkey,
                                    status="SUPPRESSED" if suppressed else "PENDING", next_attempt_at=None if suppressed else now,
                                    payload=payload, created_at=now,
                                    last_error=f"throttled: another {event} for this flow was sent within {cfg.throttle_seconds}s" if suppressed else "")
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
            n += 1
        except IntegrityError:
            pass  # already recorded for this channel: idempotent
    return n


def notify(engine: Engine, **kw) -> int:
    """Fire-and-forget wrapper for producers: own transaction, swallows every error."""
    try:
        with Session(engine) as db:
            n = emit(db, **kw)
            db.commit()
            return n
    except Exception:  # noqa: BLE001 - notification problems must never affect the caller
        log.exception("could not record notification %s", kw.get("event"))
        return 0


# ---------------------------------------------------------------------------- payload builders
def _source_of(triggered_by: str | None) -> str:
    t = triggered_by or ""
    return "schedule" if t.startswith("schedule:") else "API trigger" if t.startswith("trigger:") else "user" if t else "unknown"


def execution_payload(store: Store, run_id: str, event: str, base_url: str | None = None) -> dict:
    run = store.run_info(run_id)
    targets = store.target_status(run_id)
    sev = {"execution.completed": "success", "execution.started": "info", "execution.partial": "warning"}.get(event, "error")
    status = run["status"]
    written = sum(t["records_written"] for t in targets.values())
    rejected = sum(t["records_failed"] for t in targets.values())
    title = {"execution.started": "Execution started", "execution.completed": "Execution completed",
             "execution.failed": "Execution FAILED", "execution.partial": "Execution partially succeeded"}.get(event, event)
    p = {"event": event, "severity": sev, "title": f"{title}: {run['flow_code']} v{run['flow_version']} ({run['environment_code']})",
         "facts": [["Integration", f"{run['flow_code']} v{run['flow_version']}"], ["Environment", run["environment_code"]],
                   ["Status", status], ["Started by", _source_of(run["triggered_by"])],
                   ["Records written", f"{written:,}"], ["Records rejected", f"{rejected:,}"]],
         "details": [], "at": utcnow().isoformat() + "Z", "run_id": run_id}
    for t, v in targets.items():
        line = f"target {t}: {v['status']} ({v['records_written']:,} written, {v['records_failed']:,} rejected)"
        if v["error"]:
            line += f" — {redact(v['error'])}"
        p["details"].append(line)
    if run.get("error"):
        p["details"].append(redact(run["error"]))
    if base_url:
        p["link"] = f"{base_url.rstrip('/')}/executions/{run_id}"
    return p


def simple_payload(event: str, severity: str, title: str, facts: list[list[str]], details: list[str] | None = None,
                   link: str | None = None) -> dict:
    p = {"event": event, "severity": severity, "title": title, "facts": facts, "details": [redact(d) for d in (details or [])],
         "at": utcnow().isoformat() + "Z"}
    if link:
        p["link"] = link
    return p


def notify_execution_finished(engine: Engine, store: Store, run_id: str, base_url: str | None = None) -> None:
    """Emit completed/failed/partial plus connector.failure for targets that died on a connector error."""
    run = store.run_info(run_id)
    if not run or not run.get("org_id"):
        return
    ev = {"SUCCEEDED": "execution.completed", "FAILED": "execution.failed", "PARTIAL_SUCCESS": "execution.partial"}.get(run["status"])
    stamp = str(run["finished_at"])
    common = dict(org_id=run["org_id"], env_code=run["environment_code"], flow_code=run["flow_code"])
    if ev:
        notify(engine, event=ev, payload=execution_payload(store, run_id, ev, base_url),
               dedupe_key=f"exec:{run_id}:{run['status']}:{stamp}", **common)
    for t, v in store.target_status(run_id).items():
        if v["status"] == "FAILED" and (v["error"] or "").startswith("ConnectorError"):
            notify(engine, event="connector.failure", dedupe_key=f"exec:{run_id}:conn:{t}:{stamp}", **common,
                   payload=simple_payload("connector.failure", "error", f"Connector failure: {run['flow_code']} / {t} ({run['environment_code']})",
                                          [["Integration", run["flow_code"]], ["Environment", run["environment_code"]], ["Target", t]],
                                          [v["error"]], f"{base_url.rstrip('/')}/executions/{run_id}" if base_url else None))


def notify_execution_started(engine: Engine, store: Store, run_id: str, base_url: str | None = None) -> None:
    run = store.run_info(run_id)
    if run and run.get("org_id"):
        notify(engine, org_id=run["org_id"], event="execution.started", env_code=run["environment_code"], flow_code=run["flow_code"],
               payload=execution_payload(store, run_id, "execution.started", base_url), dedupe_key=f"exec:{run_id}:started:{run['started_at']}")


# ---------------------------------------------------------------------------- dispatcher
class Dispatcher:
    def __init__(self, engine: Engine, secrets: SecretsProvider, clock: Callable[[], datetime] = utcnow, *,
                 allow_private: bool = False, allow_http: bool = False, worker_stale_seconds: float = 45.0,
                 base_url: str | None = None):
        self.engine, self.secrets, self.clock = engine, secrets, clock
        self.allow_private, self.allow_http, self.base_url = allow_private, allow_http, base_url
        self.worker_stale_seconds = worker_stale_seconds
        self.store = Store(engine, create_tables=False)

    def run_forever(self, interval_s: float = 5.0, stop=None) -> None:
        log.info("notifier started (tick every %.1fs)", interval_s)
        while not (stop and stop.is_set()):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("notifier tick failed")
            (stop.wait(interval_s) if stop else time.sleep(interval_s))

    def tick(self, now: datetime | None = None) -> dict:
        now = now or self.clock()
        stats = {"sent": 0, "retry": 0, "abandoned": 0, "workers_flagged": 0, "agents_flagged": 0}
        stats["workers_flagged"] = self.monitor_workers(now)
        stats["agents_flagged"] = self.monitor_agents(now)
        with Session(self.engine) as db:
            ids = db.scalars(select(m.NotificationHistory.id).where(
                ((m.NotificationHistory.status == "PENDING") & (m.NotificationHistory.next_attempt_at <= now)) |
                ((m.NotificationHistory.status == "SENDING") & (m.NotificationHistory.lease_until <= now)))
                .order_by(m.NotificationHistory.created_at).limit(100)).all()
        for hid in ids:
            r = self.deliver(hid, now)
            if r:
                stats[r] += 1
        return stats

    def deliver(self, history_id: str, now: datetime) -> str | None:
        with Session(self.engine) as db:
            claimed = db.execute(update(m.NotificationHistory).where(
                m.NotificationHistory.id == history_id,
                ((m.NotificationHistory.status == "PENDING") & (m.NotificationHistory.next_attempt_at <= now)) |
                ((m.NotificationHistory.status == "SENDING") & (m.NotificationHistory.lease_until <= now)))
                .values(status="SENDING", lease_until=now + LEASE, attempts=m.NotificationHistory.attempts + 1)).rowcount
            db.commit()
            if claimed != 1:
                return None  # another dispatcher instance has it
            h = db.get(m.NotificationHistory, history_id)
            cfg = db.get(m.NotificationConfig, h.config_id)
            if not cfg or not cfg.enabled:
                h.status, h.last_error = "ABANDONED", "channel was deleted or disabled"
                db.commit()
                return "abandoned"
            secrets = self.secrets.get(cfg.secret_ref) if cfg.secret_ref else {}
            res = channels.send(cfg.kind, cfg.settings or {}, secrets, h.payload, h.id,
                                allow_private=self.allow_private, allow_http=self.allow_http)
            if res.ok:
                h.status, h.sent_at, h.last_error = "SENT", now, ""
                out = "sent"
            elif res.permanent or h.attempts >= MAX_ATTEMPTS:
                h.status, h.last_error = "ABANDONED", res.error
                out = "abandoned"
            else:
                h.status, h.last_error = "PENDING", res.error
                h.next_attempt_at = now + timedelta(seconds=BACKOFF_SECONDS[min(h.attempts, len(BACKOFF_SECONDS)) - 1])
                out = "retry"
            h.lease_until = None
            db.commit()
            return out

    def monitor_workers(self, now: datetime) -> int:
        """A worker that stopped reporting while it held a run crashed (graceful stops unregister themselves)."""
        cutoff = now.replace(tzinfo=timezone.utc).timestamp() - self.worker_stale_seconds
        n = 0
        with self.engine.begin() as c:
            rows = c.execute(select(workers_table).where(workers_table.c.last_seen < cutoff,
                                                         workers_table.c.current_run.is_not(None))).mappings().all()
        for w in rows:
            run = self.store.run_info(w["current_run"])
            if not run or not run.get("org_id") or run["status"] not in ("RUNNING", "QUEUED"):
                continue
            n += notify(self.engine, org_id=run["org_id"], event="worker.failure", env_code=run["environment_code"], flow_code=run["flow_code"],
                        dedupe_key=f"worker:{w['id']}:{w['current_run']}",
                        payload=simple_payload("worker.failure", "error", f"Worker stopped while running {run['flow_code']} ({run['environment_code']})",
                                               [["Worker", w["id"]], ["Host", w["host"]], ["Integration", run["flow_code"]],
                                                ["Environment", run["environment_code"]], ["Run status", run["status"]]],
                                               ["Another worker will resume the run from its last checkpoint once the job lease expires."],
                                               f"{self.base_url.rstrip('/')}/executions/{w['current_run']}" if self.base_url else None))
        return n

    def monitor_agents(self, now: datetime, stale_seconds: float = 90.0) -> int:
        """agent.offline: an ACTIVE Secure Agent whose heartbeat stopped. Once per outage (keyed on its last heartbeat)."""
        n = 0
        with Session(self.engine) as db:
            agents = db.scalars(select(m.SecureAgent).where(m.SecureAgent.status == "ACTIVE", m.SecureAgent.last_heartbeat.is_not(None),
                                                            m.SecureAgent.last_heartbeat < now - timedelta(seconds=stale_seconds))).all()
            for a in agents:
                n += emit(db, org_id=a.org_id, event="agent.offline", env_code=None, flow_code=None, dedupe_key=f"agent:{a.id}:{a.last_heartbeat.isoformat()}",
                          payload=simple_payload("agent.offline", "error", f"Secure Agent '{a.name}' is offline",
                                                 [["Agent", a.name], ["Host", a.hostname or "?"], ["Last heartbeat", a.last_heartbeat.isoformat() + "Z"], ["Version", a.version or "?"]],
                                                 ["Integrations that use connections bound to this agent will fail with a retryable AGENT_OFFLINE error until it is back."],
                                                 f"{self.base_url.rstrip('/')}/agents" if self.base_url else None), now=now)
            db.commit()
        return n

    def send_test(self, cfg: m.NotificationConfig, by: str) -> channels.DeliveryResult:
        """Immediate synchronous test delivery (not stored in the outbox)."""
        secrets = self.secrets.get(cfg.secret_ref) if cfg.secret_ref else {}
        payload = simple_payload("test", "info", f"Test notification from UDI ({cfg.name})",
                                 [["Channel", cfg.name], ["Requested by", by]], ["If you can read this, the channel works."])
        return channels.send(cfg.kind, cfg.settings or {}, secrets, payload, "test", allow_private=self.allow_private, allow_http=self.allow_http)

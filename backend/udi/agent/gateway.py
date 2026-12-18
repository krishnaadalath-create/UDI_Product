"""Control-plane side of the Secure Agent channel: signs instructions, queues them for the agent, waits for the result.

Fails FAST (retryable) when the agent is offline, so the engine's retry/resume policy applies instead of a long hang; refuses
revoked or outdated agents outright. A timed-out instruction is marked EXPIRED so a late agent result is ignored; the caller
then retries with the SAME idempotency key and the connector's own reconcile/ledger prevents duplicates."""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from udi.agent import protocol as P
from udi.platform import models as m
from udi.sdk import ConnectorError

OFFLINE_AFTER_SECONDS = 60
DEFAULT_MIN_VERSION = "1.0.0"
MAX_PAYLOAD_BYTES = 32_000_000


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def version_tuple(v: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in str(v).split(".")[:3])
    except ValueError:
        return (0,)


class AgentGateway:
    def __init__(self, engine: Engine, server_priv_b64: str, *, min_version: str = DEFAULT_MIN_VERSION, offline_after: float = OFFLINE_AFTER_SECONDS,
                 poll_interval: float = 0.1, clock: Callable[[], datetime] = utcnow):
        self.engine, self.key, self.min_version, self.offline_after = engine, server_priv_b64, min_version, offline_after
        self.poll_interval, self.clock = poll_interval, clock
        self.public_key = P.public_from_private(server_priv_b64)

    # ------------------------------------------------------------------ availability
    def check_agent(self, agent_id: str, org_id: str) -> m.SecureAgent:
        with Session(self.engine) as db:
            a = db.get(m.SecureAgent, agent_id)
            if not a or a.org_id != org_id:
                raise ConnectorError("the Secure Agent for this connection does not exist", "AGENT_NOT_FOUND", False)
            if a.status != "ACTIVE":
                raise ConnectorError(f"Secure Agent '{a.name}' has been revoked", "AGENT_REVOKED", False)
            if version_tuple(a.version) < version_tuple(self.min_version):
                raise ConnectorError(f"Secure Agent '{a.name}' runs version {a.version or '?'}; at least {self.min_version} is required. Upgrade the agent.", "AGENT_OUTDATED", False)
            if not a.last_heartbeat or (self.clock() - a.last_heartbeat).total_seconds() > self.offline_after:
                raise ConnectorError(f"Secure Agent '{a.name}' is offline (no heartbeat in the last {int(self.offline_after)}s)", "AGENT_OFFLINE", True)
            db.expunge(a)
            return a

    # ------------------------------------------------------------------ call
    def call(self, agent_id: str, org_id: str, op: str, ctype: str, settings: dict, secret_refs: dict, args: dict, *, timeout: float = 120.0,
             destination: str = "") -> Any:
        self.check_agent(agent_id, org_id)
        now = self.clock()
        rid = str(uuid.uuid4())
        ins = {"id": rid, "agent_id": agent_id, "op": op, "ctype": ctype, "settings": settings, "secret_refs": secret_refs, "args": args,
               "iat": int(time.time()), "exp": int(time.time() + timeout + 30)}
        payload = json.dumps({"i": ins, "sig": P.sign_instruction(self.key, ins)}, separators=(",", ":"))
        if len(payload) > MAX_PAYLOAD_BYTES:
            raise ConnectorError(f"the instruction is {len(payload):,} bytes (limit {MAX_PAYLOAD_BYTES:,}); reduce the flow's chunk size for agent-bound targets", "PAYLOAD_TOO_LARGE", False)
        with Session(self.engine) as db:
            db.add(m.AgentRpc(id=rid, agent_id=agent_id, org_id=org_id, op=op, connector_type=ctype, destination=destination[:300], payload=payload,
                              status="PENDING", created_at=now, expires_at=now + timedelta(seconds=timeout), bytes_out=len(payload)))
            db.commit()
        deadline = time.monotonic() + timeout
        while True:
            with Session(self.engine) as db:
                r = db.get(m.AgentRpc, rid)
                st = r.status
                if st in ("DONE", "FAILED"):
                    return self._unpack(json.loads(r.result) if r.result else {}, op)
                agent = db.get(m.SecureAgent, agent_id)
                if agent.status != "ACTIVE":
                    db.execute(update(m.AgentRpc).where(m.AgentRpc.id == rid, m.AgentRpc.status.in_(("PENDING", "DELIVERED"))).values(
                        status="FAILED", error_code="AGENT_REVOKED", completed_at=self.clock()))
                    db.commit()
                    raise ConnectorError(f"Secure Agent '{agent.name}' was revoked", "AGENT_REVOKED", False)
                if time.monotonic() >= deadline:
                    db.execute(update(m.AgentRpc).where(m.AgentRpc.id == rid, m.AgentRpc.status.in_(("PENDING", "DELIVERED"))).values(
                        status="EXPIRED", error_code="AGENT_TIMEOUT", completed_at=self.clock()))
                    db.commit()
                    what = "did not pick up" if st == "PENDING" else "did not finish"
                    raise ConnectorError(f"Secure Agent '{agent.name}' {what} the {op} instruction within {int(timeout)}s. The operation may or may not have been "
                                         "applied; the engine retries with the same idempotency key.", "AGENT_TIMEOUT", True)
            time.sleep(self.poll_interval)

    @staticmethod
    def _unpack(body: dict, op: str) -> Any:
        if body.get("ok"):
            return body.get("result")
        e = body.get("error") or {}
        raise ConnectorError(str(e.get("message", f"the agent failed to run {op}"))[:500], str(e.get("code", "AGENT_ERROR")), bool(e.get("retryable", False)))


_gateway: AgentGateway | None = None


def set_gateway(g: AgentGateway | None) -> None:
    global _gateway
    _gateway = g


def get_gateway() -> AgentGateway:
    if _gateway is None:
        raise ConnectorError("Secure Agent support is not configured on this server (UDI_AGENT_SIGNING_KEY)", "AGENT_UNAVAILABLE", False)
    return _gateway

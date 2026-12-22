"""The Secure Agent runtime. Runs in the customer network; connects OUTBOUND ONLY to the UDI control plane.

For every instruction (a signed RPC) the agent, in this order:
  1. verifies the control plane's signature, that the instruction is addressed to THIS agent, is unexpired and unseen;
  2. applies its LOCAL policy (allowed connector types, destinations, directories) - before any secret is read or any
     connection opened. The control plane cannot widen this policy;
  3. resolves credentials from its LOCAL secret store (the control plane only ever names them);
  4. runs the real connector under the agent's own egress policy, with concurrency and size limits;
  5. returns the result, and logs a structured line locally (operation, connector type, destination, outcome, counts -
     never settings, secrets or record data)."""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import logging.handlers
import os
import platform
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from udi.agent import AGENT_VERSION
from udi.agent import protocol as P
from udi.agent.policy import AgentPolicy, LocalSecrets, PolicyDenied, SecretMissing
from udi.sdk import ConnectionConfig, ConnectorError
from udi.connectors.database import spec as dbfiles
from udi.sdk.egress import policy_context

log = logging.getLogger("udi.agent")
MAX_SESSIONS, SESSION_TTL = 16, 300.0


class AgentStopped(Exception):
    pass


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        d = {"ts": round(record.created, 3), "level": record.levelname, "msg": record.getMessage()}
        d.update(getattr(record, "fields", {}))
        return json.dumps(d, default=str)


def setup_logging(path: str | None, level: str = "INFO") -> None:
    log.setLevel(level)
    log.handlers.clear()
    h: logging.Handler = logging.handlers.RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5, encoding="utf-8") if path else logging.StreamHandler()
    h.setFormatter(_JsonFormatter())
    log.addHandler(h)
    log.propagate = False


@dataclass
class _Session:
    connector: Any
    gen: Any
    pending: Any = None
    last_used: float = field(default_factory=time.monotonic)


def _real_types() -> dict:
    from udi.platform.registry import CONNECTOR_TYPES
    return {k: v for k, v in CONNECTOR_TYPES.items() if k != "remote"}  # an agent must never run "remote" (no relaying/recursion)


class AgentRuntime:
    def __init__(self, config: dict, *, http: httpx.Client | None = None, secrets: LocalSecrets | None = None, private_key: str | None = None):
        self.cfg = config
        self.url = str(config["control_plane_url"]).rstrip("/")
        self.agent_id = config["agent_id"]
        self.server_pub = config["server_public_key"]
        self.priv = private_key or open(config["private_key_file"], encoding="utf-8").read().strip()
        self.policy = AgentPolicy.from_config(config)
        self.secrets = secrets or LocalSecrets(config.get("secrets_file"))
        self.max_payload = int(float(config.get("max_payload_mb", 32)) * 1_000_000)
        self.rpc_timeout = float(config.get("rpc_timeout_seconds", 300))
        self.sem = threading.BoundedSemaphore(int(config.get("max_parallel", 4)))
        self.http = http or httpx.Client(verify=(config.get("ca_bundle") or bool(config.get("verify_tls", True))), timeout=60.0, trust_env=False)
        self._stop = threading.Event()
        self._seen: collections.deque = collections.deque(maxlen=20_000)
        self._seen_set: set[str] = set()
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()
        self._active = 0
        self._started = time.monotonic()
        self.key_lock = threading.Lock()
        from udi.agent.execution import RunManager
        self.runs = RunManager(self)  # whole-execution mode (disabled unless agent.json says allow_execution)

    # ------------------------------------------------------------------ transport
    def _post(self, path: str, obj: dict, timeout: float = 60.0) -> httpx.Response:
        body = json.dumps(obj, separators=(",", ":")).encode()
        with self.key_lock:
            priv = self.priv
        headers = {**P.sign_request(priv, self.agent_id, "POST", path, body), "Content-Type": "application/json"}
        return self.http.post(self.url + path, content=body, headers=headers, timeout=timeout)

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------ loops
    def run_forever(self) -> None:
        log.info("agent started", extra={"fields": {"agent": self.agent_id, "version": AGENT_VERSION, "max_parallel": self.sem._value}})
        threads = [threading.Thread(target=self._heartbeat_loop, daemon=True, name="heartbeat")]
        threads += [threading.Thread(target=self._poll_loop, daemon=True, name=f"poll-{i}") for i in range(int(self.cfg.get("max_parallel", 4)))]
        [t.start() for t in threads]
        while not self._stop.is_set():
            self._stop.wait(0.5)
        for t in threads:
            t.join(timeout=3)
        self._close_all_sessions()
        log.info("agent stopped", extra={"fields": {"agent": self.agent_id}})

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.heartbeat()
            except AgentStopped:
                return
            except Exception as e:  # noqa: BLE001
                log.warning("heartbeat failed", extra={"fields": {"error": type(e).__name__}})
            self._stop.wait(float(self.cfg.get("heartbeat_seconds", 15)))

    def _poll_loop(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                if not self.poll_once():
                    backoff = 1.0
            except AgentStopped:
                return
            except Exception as e:  # noqa: BLE001 - never let a poll thread die
                log.warning("poll failed", extra={"fields": {"error": type(e).__name__}})
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)

    def _auth_failure(self, r: httpx.Response) -> None:
        if r.status_code == 403:  # revoked: stop for good
            log.error("this agent has been revoked by the control plane; stopping", extra={"fields": {"agent": self.agent_id}})
            self.stop()
            raise AgentStopped()
        if r.status_code == 401:
            raise RuntimeError("authentication rejected (check the agent's clock; skew must be under 2 minutes)")

    def heartbeat(self) -> dict:
        info = {"version": AGENT_VERSION, "hostname": socket.gethostname(), "platform": platform.platform()[:100], "active_rpcs": self._active,
                "sessions": len(self._sessions), "uptime_s": int(time.monotonic() - self._started),
                "allowed_types": sorted(self.policy.allowed_types), "policy_digest": self.policy_digest(),
                "allowed_hosts_count": len(self.policy.allowed_hosts), "allowed_dirs_count": len(self.policy.allowed_dirs), **self.runs.info()}
        r = self._post("/api/v1/agent/heartbeat", info)
        self._auth_failure(r)
        r.raise_for_status()
        resp = r.json()
        if resp.get("rotate_recommended"):
            self.rotate_key()
        return resp

    def policy_digest(self) -> str:
        p = self.policy
        return hashlib.sha256(json.dumps([sorted(p.allowed_types), sorted(p.allowed_hosts), sorted(p.allowed_dirs), p.require_https], sort_keys=True).encode()).hexdigest()[:16]

    def poll_once(self) -> bool:
        """One long-poll. Returns True if an instruction was handled."""
        wait = float(self.cfg.get("poll_wait_seconds", 20))
        r = self._post("/api/v1/agent/poll", {"wait_seconds": wait}, timeout=wait + 20)
        self._auth_failure(r)
        r.raise_for_status()
        rpc = r.json().get("rpc")
        if not rpc:
            return False
        with self.sem:
            result = self.handle(rpc["payload"], rpc["id"])
        pr = self._post("/api/v1/agent/result", {"rpc_id": rpc["id"], "result": result}, timeout=120)
        self._auth_failure(pr)
        pr.raise_for_status()
        return True

    # ------------------------------------------------------------------ key rotation
    def rotate_key(self) -> None:
        new_priv, new_pub = P.generate_keypair()
        r = self._post("/api/v1/agent/rotate", {"new_public_key": new_pub})
        self._auth_failure(r)
        r.raise_for_status()
        path = self.cfg["private_key_file"]
        tmp = path + ".new"
        if os.path.exists(tmp):
            os.unlink(tmp)
        P.write_private_key(tmp, new_priv)
        with self.key_lock:
            os.replace(tmp, path)  # the new identity replaces the old on disk only AFTER the server accepted it
            self.priv = new_priv
        log.info("key rotated", extra={"fields": {"agent": self.agent_id, "fingerprint": P.fingerprint(new_pub)}})

    # ------------------------------------------------------------------ instruction handling
    def handle(self, payload: str, rpc_id: str = "") -> dict:
        t0 = time.monotonic()
        fields: dict = {"rpc": rpc_id}
        try:
            env = json.loads(payload)
            ins, sig = env["i"], env["sig"]
            if not P.verify_instruction(self.server_pub, ins, sig):
                raise PolicyDenied("instruction signature is invalid")
            if ins.get("agent_id") != self.agent_id:
                raise PolicyDenied("instruction is addressed to a different agent")
            if int(ins.get("exp", 0)) < time.time():
                raise PolicyDenied("instruction has expired")
            self._remember(ins["id"])
            fields.update(op=ins["op"], ctype=ins["ctype"])
            if ins["op"] == "run_flow":  # a WHOLE execution: its own consent switch, per-connection policy checks and local secret resolution live in RunManager
                out = self.runs.accept(ins)
                fields["outcome"] = "ok"
                return {"ok": True, "result": out}
            settings = {k: v for k, v in (ins.get("settings") or {}).items() if not str(k).startswith("_")}
            fields["dest"] = self._dest_label(ins["ctype"], settings)
            self.policy.check(ins["ctype"], settings)  # LOCAL policy first: before secrets, before any connection
            merged = {**settings, **self.secrets.resolve(ins.get("secret_refs") or {})}
            with self._counting(), policy_context(self.policy.egress_policy()), dbfiles.file_dirs_context(self.policy.allowed_dirs):
                out = self._execute(ins["op"], ins["ctype"], merged, ins.get("args") or {}, fields)
            body = json.dumps(out, default=str)
            if len(body) > self.max_payload:
                raise ConnectorError(f"the result is {len(body):,} bytes (limit {self.max_payload:,}); reduce the chunk size", "RESPONSE_TOO_LARGE", False)
            fields["outcome"] = "ok"
            return {"ok": True, "result": out}
        except PolicyDenied as e:
            fields.update(outcome="denied", error_code="POLICY_DENIED")
            return {"ok": False, "error": {"code": "POLICY_DENIED", "message": f"refused by the agent's local policy: {e}", "retryable": False}}
        except SecretMissing as e:
            fields.update(outcome="error", error_code="SECRET_MISSING")
            return {"ok": False, "error": {"code": "SECRET_MISSING", "message": str(e), "retryable": False}}
        except ConnectorError as e:
            fields.update(outcome="error", error_code=e.code)
            return {"ok": False, "error": {"code": e.code, "message": str(e)[:500], "retryable": e.retryable}}
        except Exception as e:  # noqa: BLE001
            fields.update(outcome="error", error_code="AGENT_ERROR")
            log.exception("unexpected error running an instruction")
            return {"ok": False, "error": {"code": "AGENT_ERROR", "message": f"the agent hit an unexpected {type(e).__name__}", "retryable": False}}
        finally:
            fields["ms"] = int((time.monotonic() - t0) * 1000)
            log.info("rpc", extra={"fields": fields})

    @staticmethod
    def _dest_label(ctype: str, s: dict) -> str:
        try:
            hosts, dirs = AgentPolicy.destinations(ctype, s)
            return (f"{hosts[0][0]}:{hosts[0][1]}" if hosts else (os.path.basename(str(dirs[0]).rstrip("/\\")) if dirs else ""))[:100]
        except PolicyDenied:
            return "?"

    def _remember(self, rid: str) -> None:
        with self._lock:
            if rid in self._seen_set:
                raise PolicyDenied("instruction was already executed (replay)")
            if len(self._seen) == self._seen.maxlen:
                self._seen_set.discard(self._seen[0])
            self._seen.append(rid)
            self._seen_set.add(rid)

    def _counting(self):
        outer = self

        class _C:
            def __enter__(self):
                with outer._lock:
                    outer._active += 1

            def __exit__(self, *a):
                with outer._lock:
                    outer._active -= 1
        return _C()

    # ------------------------------------------------------------------ operations
    def _connector(self, ctype: str, settings: dict):
        cls = _real_types().get(ctype)
        if cls is None:
            raise PolicyDenied(f"connector type '{ctype}' is not available")
        cfg = ConnectionConfig(connector_type=ctype, settings=settings)
        c = cls(cfg)
        problems = c.validate_config(cfg)
        if problems:
            c.close()
            raise ConnectorError("invalid connection settings: " + "; ".join(problems)[:300], "INVALID_CONFIG", False)
        return c

    def _execute(self, op: str, ctype: str, settings: dict, a: dict, fields: dict) -> Any:
        self._reap_sessions()
        if op == "read_batch":
            return self._read_batch(ctype, settings, a, fields)
        if op == "read_close":
            self._drop_session(a.get("session"))
            return {}
        c = self._connector(ctype, settings)
        try:
            if op == "test_connection":
                c.test_connection()
                return {}
            if op == "discover_schema":
                return c.discover_schema(a["object"], a.get("options") or {}).model_dump()
            if op == "prepare_write":
                c.prepare_write(a["object"])
                return {}
            if op == "write":
                recs = P.decode_records(a["records"])
                fields["records"] = len(recs)
                return c.write(a["object"], recs, idempotency_key=a["idempotency_key"], options=a.get("options") or {}).model_dump()
            if op == "reconcile":
                return {"value": c.reconcile(a["object"], a["idempotency_key"])}
            if op == "finalize_write":
                c.finalize_write(a["object"], options=a.get("options") or {})
                return {}
            raise PolicyDenied(f"operation '{op}' is not supported")
        finally:
            c.close()

    def _read_batch(self, ctype: str, settings: dict, a: dict, fields: dict) -> dict:
        sid = a.get("session")
        with self._lock:
            s = self._sessions.get(sid) if sid else None
        if sid and s is None and a.get("cursor") is None:
            raise ConnectorError("the read session was lost (agent restarted or session expired); the engine will re-read", "SESSION_LOST", True)
        if s is None:
            if len(self._sessions) >= MAX_SESSIONS:
                raise ConnectorError("too many concurrent read sessions on this agent", "SESSION_LIMIT", True)
            c = self._connector(ctype, settings)
            gen = c.read(a["object"], batch_size=int(a.get("batch_size") or 1000), cursor=a.get("cursor"), options=a.get("options") or {})
            sid = uuid.uuid4().hex
            s = _Session(connector=c, gen=gen)
            try:
                s.pending = next(gen, None)
            except BaseException:
                c.close()
                raise
            with self._lock:
                self._sessions[sid] = s
        batch = s.pending
        try:
            s.pending = next(s.gen, None)  # look ahead: lets us say "done" without an extra empty round trip
        except BaseException:
            self._drop_session(sid)
            raise
        s.last_used = time.monotonic()
        done = s.pending is None
        if done:
            self._drop_session(sid)
        recs = batch.records if batch else []
        fields["records"] = len(recs)
        return {"session": sid, "records": P.encode_records(recs), "done": done, "next_cursor": batch.next_cursor if batch else None}

    def _drop_session(self, sid: str | None) -> None:
        with self._lock:
            s = self._sessions.pop(sid, None) if sid else None
        if s:
            try:
                s.gen.close()
                s.connector.close()
            except Exception:  # noqa: BLE001
                pass

    def _reap_sessions(self) -> None:
        now = time.monotonic()
        with self._lock:
            old = [k for k, s in self._sessions.items() if now - s.last_used > SESSION_TTL]
        for k in old:
            self._drop_session(k)

    def _close_all_sessions(self) -> None:
        for k in list(self._sessions):
            self._drop_session(k)


# ------------------------------------------------------------------------------------------------ enrolment
def enroll(url: str, token: str, name: str, config_path: str, key_path: str, *, verify: Any = True, extra_config: dict | None = None,
           client: httpx.Client | None = None) -> dict:
    """Generate the agent's identity LOCALLY, prove possession of it, enrol, and write the config (deny-all policy by default)."""
    priv, pub = P.generate_keypair()
    proof = P.sign(priv, f"udi-enroll:{token}:{name}:{pub}".encode())
    c = client or httpx.Client(verify=verify, timeout=30.0, trust_env=False)
    r = c.post(url.rstrip("/") + "/api/v1/agent/enroll", json={"token": token, "name": name, "public_key": pub, "proof": proof, "version": AGENT_VERSION,
                                                           "hostname": socket.gethostname(), "platform": platform.platform()[:100]})
    if r.status_code != 200:
        raise RuntimeError(f"enrolment refused ({r.status_code}): {r.json().get('error', {}).get('message', r.text)[:200]}")
    d = r.json()
    P.write_private_key(key_path, priv)  # only now, after the server accepted the public key
    cfg = {"control_plane_url": url.rstrip("/"), "agent_id": d["agent_id"], "server_public_key": d["server_public_key"], "private_key_file": key_path,
           "allowed_types": [], "allowed_hosts": [], "allowed_dirs": [], "require_https": True, "allow_loopback": False, "secrets_file": None,
           "log_file": "agent.log", "max_parallel": 4, "rpc_timeout_seconds": 300, "max_payload_mb": 32, "poll_wait_seconds": 20, "heartbeat_seconds": 15,
           "verify_tls": True, **(extra_config or {})}
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    return cfg

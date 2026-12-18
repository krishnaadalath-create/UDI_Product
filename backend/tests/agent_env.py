"""Harness: the REAL API on a real port (uvicorn in a thread) + REAL Secure Agent runtimes talking to it over HTTP."""
import json
import socket
import threading
import time

import httpx
import uvicorn
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from udi.agent import protocol as P
from udi.agent.runtime import AgentRuntime, enroll
from udi.api.app import Settings, create_app
from udi.engine.store import md as exec_md
from udi.jobs import jobs_md
from udi.platform import models as m
from udi.platform.bootstrap import bootstrap
from udi.platform.security import InMemorySecrets
from udi.platform.secrets_store import secrets_md

PW = "correct-horse-battery"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class LiveApi:
    def __init__(self, tmp_path, **settings):
        self.url_db = f"sqlite:///{(tmp_path / 'udi.db').as_posix()}"
        self.eng = create_engine(self.url_db)
        m.Base.metadata.create_all(self.eng)
        exec_md.create_all(self.eng)
        jobs_md.create_all(self.eng)
        secrets_md.create_all(self.eng)
        with Session(self.eng) as s:
            bootstrap(s, "acme", "Acme", "admin@acme.com", PW)
            bootstrap(s, "other", "Other", "admin@other.com", PW)
        self.server_priv, self.server_pub = P.generate_keypair()
        self.secrets = InMemorySecrets()
        self.app = create_app(Settings(database_url=self.url_db, jwt_secret="x" * 40, secrets=self.secrets, inline_worker=True, agent_signing_key=self.server_priv,
                                       login_attempts_per_minute=999, **settings))
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        cfg = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="error")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                break
            time.sleep(0.05)
        self.http = httpx.Client(base_url=self.base + "/api/v1", timeout=60.0)
        self.admin = self.login("admin@acme.com")
        self.other = self.login("admin@other.com")
        self.agents: list[AgentRuntime] = []
        self.threads: list[threading.Thread] = []

    def login(self, email, pw=PW):
        r = self.http.post("/auth/login", json={"email": email, "password": pw})
        assert r.status_code == 200, r.text
        return {"Authorization": "Bearer " + r.json()["access_token"]}

    def user(self, email, role, env=None):
        uid = self.http.post("/users", json={"email": email, "password": PW + "!"}, headers=self.admin).json()["id"]
        assert self.http.post(f"/users/{uid}/roles", json={"role": role, "environment": env}, headers=self.admin).status_code == 201
        return self.login(email, PW + "!")

    def get(self, path, headers=None, **kw):
        return self.http.get(path, headers=headers or self.admin, **kw)

    def post(self, path, body=None, headers=None, **kw):
        return self.http.post(path, json=body if body is not None else {}, headers=headers or self.admin, **kw)

    def put(self, path, body, headers=None):
        return self.http.put(path, json=body, headers=headers or self.admin)

    # ------------------------------------------------------------------ agents
    def new_token(self, name="plant-1", ttl=60, headers=None):
        r = self.post("/agents/enrollments", {"name": name, "ttl_minutes": ttl}, headers=headers)
        assert r.status_code == 201, r.text
        return r.json()

    def start_agent(self, tmp_path, name="plant-1", *, allowed_types=None, allowed_hosts=None, allowed_dirs=None, secrets=None, start=True, **cfg_over):
        d = tmp_path / f"agent-{name}"
        d.mkdir(exist_ok=True)
        tok = self.new_token(name)["token"]
        cfg = enroll(self.base, tok, name, str(d / "agent.json"), str(d / "agent.key"), extra_config={
            "allowed_types": allowed_types if allowed_types is not None else ["rest", "csv", "json", "sftp", "database", "soap", "fusion"],
            "allowed_hosts": allowed_hosts if allowed_hosts is not None else ["127.0.0.0/8"], "allowed_dirs": allowed_dirs or [], "allow_loopback": True,
            "require_https": False, "log_file": str(d / "agent.log"), "poll_wait_seconds": 1, "heartbeat_seconds": 1, "secrets_file": None, **cfg_over})
        if secrets:
            (d / "secrets.json").write_text(json.dumps(secrets))
            cfg["secrets_file"] = str(d / "secrets.json")
        rt = AgentRuntime(cfg, http=httpx.Client(timeout=60.0, trust_env=False))
        rt.dir, rt.name = d, name
        self.agents.append(rt)
        if start:
            self.run_agent(rt)
        return rt

    def run_agent(self, rt: AgentRuntime):
        from udi.agent.runtime import setup_logging
        setup_logging(rt.cfg.get("log_file"))
        t = threading.Thread(target=rt.run_forever, daemon=True)
        t.start()
        self.threads.append(t)
        deadline = time.time() + 15
        while time.time() < deadline:
            a = next((x for x in self.get("/agents").json()["items"] if x["id"] == rt.agent_id), None)
            if a and a["online"]:
                return
            time.sleep(0.1)
        raise AssertionError("agent never came online")

    def restart_agent(self, rt: AgentRuntime) -> AgentRuntime:
        rt.stop()
        time.sleep(1.5)
        fresh = AgentRuntime(rt.cfg, http=httpx.Client(timeout=60.0, trust_env=False), secrets=rt.secrets)
        fresh.dir, fresh.name = rt.dir, rt.name
        self.agents.append(fresh)
        self.run_agent(fresh)
        return fresh

    def close(self):
        for a in self.agents:
            a.stop()
        self.server.should_exit = True
        self.thread.join(timeout=5)
        for t in self.threads:
            t.join(timeout=3)
        self.http.close()

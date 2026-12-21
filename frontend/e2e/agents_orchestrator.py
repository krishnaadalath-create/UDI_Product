"""Real-Chrome E2E for Secure Agents. Usage: python agents_orchestrator.py <scratch> <backend-dir> <frontend-dir>
Real API process + real vite + real Chrome + a REAL agent process enrolled through the UI-displayed command. The REST target is on loopback, which the
control plane's egress policy denies, so only the agent can reach it."""
import json, os, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
sys.path.insert(0, str(BACKEND)); sys.path.insert(0, str(BACKEND / "tests"))
from api_fake import FakeApi
import cryptography.fernet as F
from udi.agent import protocol as P
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
work = SP / "ag"; work.mkdir(exist_ok=True)
for f in work.glob("a.db*"): f.unlink()
agent_dir = work / "agent"; agent_dir.mkdir(exist_ok=True)
for f in agent_dir.glob("*"): f.unlink()
TOKEN = "TOK-agent-live-4d3c2b1a"
def h(r):
    if r.headers.get("authorization") != f"Bearer {TOKEN}": return 401, {}, {"error": "unauthorised"}
    return 200, {}, {"data": [{"id": 1}]}
rest = FakeApi(h)
signing, _ = P.generate_keypair()
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'a.db').as_posix()}", "UDI_JWT_SECRET": "ag-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8015", "UDI_INLINE_WORKER": "1", "UDI_AGENT_SIGNING_KEY": signing, "PYTHONUNBUFFERED": "1"}
env.pop("UDI_ALLOW_LOOPBACK_CONNECTORS", None); env.pop("UDI_ALLOW_HTTP_CONNECTORS", None)
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False, e=None):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=e or env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8015"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True, e={**env, "UDI_API_URL": "http://127.0.0.1:8015"})
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8015/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    cfg = {"agentDir": str(agent_dir), "backend": str(BACKEND), "restBase": rest.base, "token": TOKEN, "py": sys.executable, "dbPath": str(work / "a.db")}
    r = subprocess.run(["node", str(SP / "agents_ui.mjs"), str(SP), json.dumps(cfg)], cwd=SP, capture_output=True, text=True, timeout=420)
    print(r.stdout, r.stderr[-1800:])
    print("REST requests that reached the target:", len(rest.requests), "| auth headers seen:", sorted({q.headers.get("authorization", "")[:14] for q in rest.requests}))
finally:
    rest.close()
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

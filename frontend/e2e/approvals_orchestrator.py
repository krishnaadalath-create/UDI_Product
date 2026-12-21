"""Real-Chrome E2E for approval workflows. Usage: python approvals_orchestrator.py <scratch> <backend-dir> <frontend-dir>
Seeds (through the real API) a flow deployed to DEV and TEST plus users, then the browser script does everything else through the UI."""
import json, os, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
import cryptography.fernet as F
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
work = SP / "ap"; work.mkdir(exist_ok=True)
for f in work.glob("p.db*"): f.unlink()
files = work / "files"; files.mkdir(exist_ok=True)
(files / "emp.csv").write_text("id,name\n1,ann\n2,bob\n")
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'p.db').as_posix()}", "UDI_JWT_SECRET": "ap-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8016", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8016"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8016/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8016/api/v1", timeout=30)
    tok = c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]; H = {"Authorization": "Bearer " + tok}
    def ok(r): assert r.status_code < 300, r.text; return r
    ok(c.post("/connections", json={"code": "files", "name": "Files", "connector_type": "csv"}, headers=H))
    for e in ("DEV", "TEST", "PROD"):
        ok(c.put(f"/connections/files/environments/{e}", json={"settings": {"base_dir": str(files)}}, headers=H))
    flow = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}},
                      {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}], "edges": [{"source": "s", "target": "t"}]}
    ok(c.post("/flows", json={"code": "emp", "name": "Employees", "definition": flow}, headers=H)); ok(c.post("/flows/emp/publish", headers=H))
    for e in ("DEV", "TEST"): ok(c.post("/flows/emp/versions/1/deployments", json={"environment": e}, headers=H))
    for email, role in (("dana@acme.com", "Designer"), ("al@acme.com", "Approver"), ("bo@acme.com", "Approver")):
        uid = ok(c.post("/users", json={"email": email, "password": "mp-amber-fjord-pass-3"}, headers=H)).json()["id"]
        ok(c.post(f"/users/{uid}/roles", json={"role": role, "environment": None}, headers=H))
    r = subprocess.run(["node", str(SP / "approvals_ui.mjs"), str(SP), json.dumps({"pw": "mp-zebra-orbit-pass-1", "upw": "mp-amber-fjord-pass-3"})], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1800:])
    prod = ok(c.get("/approvals?status=CONSUMED", headers=H)).json()["items"]
    dep = [a for a in ok(c.get("/audit?action=flow.deploy", headers=H)).json()["items"] if a["environment"] == "PROD"]
    print("server view: consumed requests:", len(prod), "| PROD deploy audit events:", len(dep), "| carries approval id:", bool(dep and dep[0]["detail"].get("approval_request")))
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

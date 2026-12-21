"""Real-Chrome E2E for publish approvals. Usage: python publish_approvals_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import csv, json, os, subprocess, sys, time
from pathlib import Path
import httpx
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # predates licensing; not what this E2E tests
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
import cryptography.fernet as F
work = SP / "pa"; work.mkdir(exist_ok=True)
for f in work.glob("p.db*"): f.unlink()
PW = "mp-zebra-orbit-pass-1"
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'p.db').as_posix()}", "UDI_JWT_SECRET": "pa-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_API_URL": "http://127.0.0.1:8021", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8021"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8021/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8021/api/v1", timeout=60)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    d = work / "data"; d.mkdir(exist_ok=True)
    with open(d / "emp.csv", "w", newline="") as f: csv.writer(f).writerows([["id", "name"], ["1", "ann"]])
    assert c.post("/connections", json={"code": "files", "name": "Files", "connector_type": "csv"}, headers=H).status_code == 201
    assert c.put("/connections/files/environments/DEV", json={"settings": {"base_dir": str(d)}}, headers=H).status_code == 200
    flow = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}},
                      {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}], "edges": [{"source": "s", "target": "t"}]}
    assert c.post("/flows", json={"code": "emp", "name": "Emp", "definition": flow}, headers=H).status_code == 201
    for email, role in (("dana@acme.com", "Designer"), ("al@acme.com", "Approver"), ("bo@acme.com", "Approver")):
        u = c.post("/users", json={"email": email, "password": PW + "!"}, headers=H).json()["id"]
        assert c.post(f"/users/{u}/roles", json={"role": role, "environment": None}, headers=H).status_code == 201
    r = subprocess.run(["node", str(SP / "publish_approvals_ui.mjs"), str(SP), json.dumps({"pw": PW, "pw2": PW + "!"})], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1800:])
    acts = c.get("/audit?limit=200", headers=H).json()["items"]
    pub = [a for a in acts if a["action"] == "flow.publish"]
    print("flow.publish audit events:", len(pub), "| names the approval:", bool(pub and pub[0]["detail"].get("approval_request")))
    print("approval audit actions:", sorted({a["action"] for a in acts if a["action"].startswith("approval.")}))
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

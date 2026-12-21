"""Real-Chrome E2E for the dashboard. Runs REAL executions through the API first, then checks what the UI shows.
Usage: python dashboard_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import csv, json, os, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
import cryptography.fernet as F
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
work = SP / "db"; work.mkdir(exist_ok=True)
for f in work.glob("d.db*"): f.unlink()
PW = "mp-zebra-orbit-pass-1"
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'd.db').as_posix()}", "UDI_JWT_SECRET": "db-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_API_URL": "http://127.0.0.1:8019", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8019"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8019/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8019/api/v1", timeout=60)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    dirs = {e: work / e.lower() for e in ("DEV", "TEST")}
    for d in dirs.values():
        d.mkdir(exist_ok=True)
        with open(d / "emp.csv", "w", newline="") as f: csv.writer(f).writerows([["id", "name"], ["1", "ann"], ["2", "bob"]])
    assert c.post("/connections", json={"code": "files", "name": "Files", "connector_type": "csv"}, headers=H).status_code == 201
    for e, d in dirs.items(): assert c.put(f"/connections/files/environments/{e}", json={"settings": {"base_dir": str(d)}}, headers=H).status_code == 200
    def flow(code, src):
        return {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": src}},
                          {"id": "t", "type": "target", "config": {"connection": "files", "object": f"{code}-out.csv"}}], "edges": [{"source": "s", "target": "t"}]}
    for code, src in (("emp", "emp.csv"), ("broken", "missing.csv")):
        assert c.post("/flows", json={"code": code, "name": code, "definition": flow(code, src)}, headers=H).status_code == 201
        assert c.post(f"/flows/{code}/publish", headers=H).status_code == 200
        for e in dirs: assert c.post(f"/flows/{code}/versions/1/deployments", json={"environment": e}, headers=H).status_code in (200, 201), code
    def run(code, e):
        r = c.post("/executions", json={"flow": code, "environment": e, "version": 1}, headers=H); assert r.status_code == 202, r.text
        rid = r.json()["id"]
        for _ in range(100):
            st = c.get(f"/executions/{rid}", headers=H).json()["status"]
            if st not in ("QUEUED", "RUNNING"): return st
            time.sleep(0.3)
    print("seeded statuses:", [run("emp", "DEV"), run("emp", "DEV"), run("broken", "DEV"), run("emp", "TEST")])
    u = c.post("/users", json={"email": "ops@acme.com", "password": PW + "!"}, headers=H).json()["id"]
    assert c.post(f"/users/{u}/roles", json={"role": "Operator", "environment": "TEST"}, headers=H).status_code == 201
    r = subprocess.run(["node", str(SP / "dashboard_ui.mjs"), str(SP), json.dumps({"pw": PW, "pw2": PW + "!"})], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1800:])
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

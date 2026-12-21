import csv, os, subprocess, sys, time, re
from pathlib import Path
import httpx
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
work = SP / "sch"; work.mkdir(exist_ok=True)
for f in work.glob("s.db*"): f.unlink()
data = work / "data"; data.mkdir(exist_ok=True)
with open(data / "in.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["id", "v"]); [w.writerow([i, i * 2]) for i in range(1, 51)]
import cryptography.fernet as F
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 's.db').as_posix()}", "UDI_JWT_SECRET": "sc-secret-" * 5,
       "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(), "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8012",
       "UDI_POLL_SECONDS": "0.3", "UDI_SCHEDULER_TICK_SECONDS": "2", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8012"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8012/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    start([sys.executable, "-m", "udi.worker"], BACKEND, "worker")
    start([sys.executable, "-m", "udi.scheduler"], BACKEND, "scheduler")
    c = httpx.Client(base_url="http://127.0.0.1:8012/api/v1", timeout=30)
    c.headers["Authorization"] = "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]
    c.post("/connections", json={"code": "files", "name": "f", "connector_type": "csv"})
    c.put("/connections/files/environments/DEV", json={"settings": {"base_dir": str(data)}})
    uid = c.post("/users", json={"email": "viewer@acme.com", "password": "quartz-meadow-pass-9"}).json()["id"]
    c.post(f"/users/{uid}/roles", json={"role": "Viewer", "environment": "DEV"})
    flow = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "in.csv"}},
                      {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}], "edges": [{"source": "s", "target": "t"}]}
    assert c.post("/flows", json={"code": "sched_flow", "name": "sf", "definition": flow}).status_code == 201
    c.post("/flows/sched_flow/publish"); c.post("/flows/sched_flow/versions/1/deployments", json={"environment": "DEV"})
    r = subprocess.run(["node", str(SP / "sch_ui.mjs"), str(SP)], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1500:])
    m = re.search(r"TOKEN=(\S+)", r.stdout)
    if m:
        tok = m.group(1); tid = tok.split("_")[2]
        good = httpx.post(f"http://127.0.0.1:8012/api/v1/hooks/{tid}", headers={"Authorization": f"Bearer {tok}"})
        bad = httpx.post(f"http://127.0.0.1:8012/api/v1/hooks/{tid}", headers={"Authorization": "Bearer nope"})
        print(f"external call with the token: {good.status_code} {good.json().get('status') if good.status_code==202 else good.text[:120]}; wrong token: {bad.status_code}")
    print("scheduler log tail:", (work / "scheduler.log").read_text()[-300:].strip().splitlines()[-2:])
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

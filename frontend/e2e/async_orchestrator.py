import csv, os, subprocess, sys, time, json
from pathlib import Path
import httpx
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
work = SP / "ui"; work.mkdir(exist_ok=True)
for f in work.glob("ui.db*"): f.unlink()
data = work / "data"; data.mkdir(exist_ok=True)
with open(data / "big.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["id", "val"]); [w.writerow([i, f"v{i}"]) for i in range(1, 300001)]
import cryptography.fernet as F
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'ui.db').as_posix()}", "UDI_JWT_SECRET": "ui-secret-" * 5,
       "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(), "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1",
       "UDI_POLL_SECONDS": "0.3", "UDI_API_URL": "http://127.0.0.1:8010"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8010"], BACKEND, "api")
    start([sys.executable, "-m", "udi.worker"], BACKEND, "w1")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8010/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8010/api/v1", timeout=30)
    c.headers["Authorization"] = "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]
    c.post("/connections", json={"code": "files", "name": "f", "connector_type": "csv"})
    c.put("/connections/files/environments/DEV", json={"settings": {"base_dir": str(data)}})
    flow = {"chunk_size": 1000, "nodes": [
        {"id": "s", "type": "source", "config": {"connection": "files", "object": "big.csv"}},
        {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}], "edges": [{"source": "s", "target": "t"}]}
    c.post("/flows", json={"code": "big", "name": "big", "definition": flow}); c.post("/flows/big/publish")
    c.post("/flows/big/versions/1/deployments", json={"environment": "DEV"})
    r = subprocess.run(["node", str(SP / "ui_async.mjs"), str(SP)], cwd=SP, capture_output=True, text=True, timeout=240)
    print(r.stdout, r.stderr[-1500:])
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

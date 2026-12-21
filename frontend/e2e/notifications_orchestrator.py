import csv, os, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
sys.path.insert(0, str(BACKEND / "tests"))
from net_fakes import Receiver
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
work = SP / "nt"; work.mkdir(exist_ok=True)
for f in work.glob("n.db*"): f.unlink()
data = work / "data"; data.mkdir(exist_ok=True)
with open(data / "in.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["id", "v"]); [w.writerow([i, "secret-row-value"]) for i in range(1, 31)]
(data / "gone.csv").unlink(missing_ok=True)
import cryptography.fernet as F
rx = Receiver()
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'n.db').as_posix()}", "UDI_JWT_SECRET": "nt-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8013", "UDI_POLL_SECONDS": "0.3", "UDI_NOTIFIER_TICK_SECONDS": "1",
       "UDI_ALLOW_PRIVATE_DESTINATIONS": "1", "UDI_PUBLIC_URL": "http://localhost:5173", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8013"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8013/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    start([sys.executable, "-m", "udi.worker"], BACKEND, "worker"); start([sys.executable, "-m", "udi.notifier"], BACKEND, "notifier")
    c = httpx.Client(base_url="http://127.0.0.1:8013/api/v1", timeout=30)
    c.headers["Authorization"] = "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]
    c.post("/connections", json={"code": "files", "name": "f", "connector_type": "csv"}); c.put("/connections/files/environments/DEV", json={"settings": {"base_dir": str(data)}})
    def mk(code, obj):
        d = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": obj}}, {"id": "t", "type": "target", "config": {"connection": "files", "object": f"{code}_out.csv"}}],
             "edges": [{"source": "s", "target": "t"}]}
        assert c.post("/flows", json={"code": code, "name": code, "definition": d}).status_code == 201
        c.post(f"/flows/{code}/publish"); c.post(f"/flows/{code}/versions/1/deployments", json={"environment": "DEV"})
    mk("ok_flow", "in.csv"); mk("bad_flow", "gone.csv")
    uid = c.post("/users", json={"email": "operator@acme.com", "password": "copper-harbor-pass-5"}).json()["id"]
    c.post(f"/users/{uid}/roles", json={"role": "Operator", "environment": "DEV"})
    r = subprocess.run(["node", str(SP / "notif_ui.mjs"), str(SP), rx.url, "http://127.0.0.1:8013"], cwd=SP, capture_output=True, text=True, timeout=400)
    print(r.stdout, r.stderr[-1800:])
finally:
    rx.close()
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

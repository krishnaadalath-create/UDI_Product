"""Real-Chrome E2E for WHOLE EXECUTION ON A SECURE AGENT. Real API process + vite + Chrome + a REAL agent process (separate OS process).
The REST source is on loopback, which the control plane may not reach, and holds canary data: afterwards EVERY control-plane table is scanned.
Usage: python agent_execution_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import json, os, sqlite3, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
sys.path.insert(0, str(BACKEND)); sys.path.insert(0, str(BACKEND / "tests"))
from api_fake import FakeApi
import cryptography.fernet as F
from udi.agent import protocol as P
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # licensing is not what this E2E tests
work = SP / "ax"; work.mkdir(exist_ok=True)
for f in work.glob("x.db*"): f.unlink()
agent_dir = work / "agent"; agent_dir.mkdir(exist_ok=True)
for f in agent_dir.glob("*"):
    if f.is_file(): f.unlink()
out_dir = work / "plant-out"; out_dir.mkdir(exist_ok=True)
for f in out_dir.glob("*"): f.unlink()
TOKEN = "TOK-plant-9c1e77b2"; CANARY = "CANARY-PAYROLL"
DATA = [{"id": i, "name": f"{CANARY}-{i}", "salary": ("oops" if i in (3, 5) else str(1000 + i))} for i in range(1, 9)]
def h(r):
    if r.headers.get("authorization") != f"Bearer {TOKEN}": return 401, {}, {"error": "unauthorised"}
    off, lim = int(r.query.get("offset", 0)), int(r.query.get("limit", 100))
    return 200, {}, {"data": DATA[off:off + lim]}
rest = FakeApi(h)
signing, _ = P.generate_keypair()
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'x.db').as_posix()}", "UDI_JWT_SECRET": "ax-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8024", "UDI_INLINE_WORKER": "1", "UDI_AGENT_SIGNING_KEY": signing, "PYTHONUNBUFFERED": "1"}
env.pop("UDI_ALLOW_LOOPBACK_CONNECTORS", None); env.pop("UDI_ALLOW_HTTP_CONNECTORS", None)
def sh(*a, cwd=BACKEND): return subprocess.run([sys.executable, "-m", *a], cwd=cwd, env={**env, "PYTHONPATH": str(BACKEND)}, check=True, capture_output=True, text=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False, e=None):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=e or env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8024"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8024/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8024/api/v1", timeout=60)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]}
    # enrol a real agent process (the customer's side)
    tok = c.post("/agents/enrollments", json={"name": "plant-1", "ttl_minutes": 30}, headers=H).json()["token"]
    sh("udi.agent", "enroll", "--url", "http://127.0.0.1:8024", "--token", tok, "--name", "plant-1", "--config", str(agent_dir / "agent.json"), "--key-file", str(agent_dir / "agent.key"), cwd=agent_dir)
    cfgp = agent_dir / "agent.json"; cfg = json.loads(cfgp.read_text())
    (agent_dir / "secrets.json").write_text(json.dumps({"crm-token": TOKEN}))
    cfg.update(allowed_types=["rest", "csv"], allowed_hosts=["127.0.0.0/8"], allowed_dirs=[str(out_dir)], allow_loopback=True, require_https=False, secrets_file=str(agent_dir / "secrets.json"),
               allow_execution=True, report_seconds=0.5, poll_wait_seconds=1, heartbeat_seconds=1, log_file=str(agent_dir / "agent.log"))
    cfgp.write_text(json.dumps(cfg, indent=2))
    start([sys.executable, "-m", "udi.agent", "run", "--config", str(cfgp)], agent_dir, "agent", e={**env, "PYTHONPATH": str(BACKEND)})
    for _ in range(60):
        a = c.get("/agents", headers=H).json()["items"]
        if a and a[0]["online"] and a[0]["info"].get("allow_execution"): break
        time.sleep(0.5)
    # the customer's integration: REST (credentials on the agent) -> CSV written on the agent
    assert c.post("/connections", json={"code": "crm", "name": "CRM", "connector_type": "rest"}, headers=H).status_code == 201
    assert c.put("/connections/crm/environments/DEV", json={"settings": {"base_url": rest.base, "auth_type": "bearer", "max_retries": "0"}, "agent_id": a[0]["id"], "secret_refs": {"token": "crm-token"}}, headers=H).status_code == 200
    assert c.post("/connections", json={"code": "files", "name": "Files", "connector_type": "csv"}, headers=H).status_code == 201
    assert c.put("/connections/files/environments/DEV", json={"settings": {"base_dir": str(out_dir)}}, headers=H).status_code == 200
    flow = {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": "crm", "object": "/employees", "options": {"records_path": "data", "page_size": 2, "pagination": {"type": "offset"}}}},
                                       {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"}, {"target": "pay", "expr": "int(salary) * 2"}]}},
                                       {"id": "t", "type": "target", "config": {"connection": "files", "object": "payroll.csv"}}], "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    assert c.post("/flows", json={"code": "payroll", "name": "Payroll", "definition": flow}, headers=H).status_code == 201
    assert c.post("/flows/payroll/publish", headers=H).status_code == 200
    assert c.post("/flows/payroll/versions/1/deployments", json={"environment": "DEV"}, headers=H).status_code == 201
    r = subprocess.run(["node", str(SP / "agent_execution_ui.mjs"), str(SP), json.dumps({"pw": "mp-zebra-orbit-pass-1"})], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1800:])
    # ---- what the control plane holds vs what the customer's machine holds
    db = sqlite3.connect(work / "x.db")
    dump = "\n".join(str(row) for (t,) in db.execute("select name from sqlite_master where type='table'").fetchall() for row in db.execute(f'select * from "{t}"'))
    print("CONTROL PLANE: canary data present anywhere in its database:", CANARY in dump or CANARY.upper() in dump,
          "| rejected value 'oops' present:", "oops" in dump, "| source credential present:", TOKEN in dump)
    print("CONTROL PLANE: rows in agent_rpcs by op:", dict(db.execute("select op, count(*) from agent_rpcs group by op").fetchall()), "| the run_flow instruction carried secret NAMES only:", "crm-token" in dump and TOKEN not in dump)
    print("PLANT: output file:", (out_dir / "payroll.csv").read_text().replace("\r", "").strip().replace("\n", " | "))
    rid = db.execute("select id from execution_runs order by started_at desc limit 1").fetchone()[0]
    lr = subprocess.run([sys.executable, "-m", "udi.agent", "runs", "--config", str(cfgp)], cwd=agent_dir, env={**env, "PYTHONPATH": str(BACKEND)}, capture_output=True, text=True)
    print("PLANT: `udi.agent runs`:", lr.stdout.strip()[:200])
    le = subprocess.run([sys.executable, "-m", "udi.agent", "errors", rid, "--config", str(cfgp)], cwd=agent_dir, env={**env, "PYTHONPATH": str(BACKEND)}, capture_output=True, text=True)
    print("PLANT: `udi.agent errors` (rejected records WITH their details, local only):", [json.loads(x)["payload"][:70] for x in le.stdout.strip().splitlines()])
finally:
    rest.close()
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

"""Real-Chrome E2E for environment promotion. Usage: python promotion_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import csv, json, os, sqlite3, subprocess, sys, time
from pathlib import Path
import httpx
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # licensing is not what this E2E tests
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
import cryptography.fernet as F
work = SP / "pr"; work.mkdir(exist_ok=True)
for f in work.glob("p.db*"): f.unlink()
PW = "mp-zebra-orbit-pass-1"
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'p.db').as_posix()}", "UDI_JWT_SECRET": "pr-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_API_URL": "http://127.0.0.1:8023", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8023"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8023/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8023/api/v1", timeout=60)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    dirs = {}
    for e in ("dev", "test", "prod"):
        d = work / e; d.mkdir(exist_ok=True); dirs[e] = str(d)
        with open(d / "emp.csv", "w", newline="") as f: csv.writer(f).writerows([["id", "name"], ["1", "Ann"], ["2", "Bob"]])
    assert c.post("/connections", json={"code": "files", "name": "Files", "connector_type": "csv"}, headers=H).status_code == 201
    for e in ("DEV", "TEST"):
        assert c.put(f"/connections/files/environments/{e}", json={"settings": {"base_dir": dirs[e.lower()]}}, headers=H).status_code == 200  # PROD deliberately NOT configured yet
    def definition(expr):
        return {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}},
                          {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"}, {"target": "NAME", "expr": expr}]}},
                          {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}], "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    assert c.post("/flows", json={"code": "emp", "name": "Employees", "definition": definition("name")}, headers=H).status_code == 201
    assert c.post("/flows/emp/publish", headers=H).json()["version"] == 1
    assert c.put("/flows/emp/draft", json={"definition": definition("upper(name)")}, headers=H).json()["version"] == 2
    assert c.post("/flows/emp/publish", headers=H).json()["version"] == 2
    u = c.post("/users", json={"email": "vic@acme.com", "password": PW + "!"}, headers=H).json()["id"]
    assert c.post(f"/users/{u}/roles", json={"role": "Viewer", "environment": None}, headers=H).status_code == 201
    cfg = {"pw": PW, "pw2": PW + "!", "prod_dir": dirs["prod"], "test_dir": dirs["test"]}
    r = subprocess.run(["node", str(SP / "promotion_ui.mjs"), str(SP), json.dumps(cfg)], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1800:])
    db = sqlite3.connect(work / "p.db")
    print("deployment records (oldest first):", [(v, e, via, bool(rb)) for v, e, via, rb in db.execute(
        "select v.version, e.code, d.via, d.rollback from flow_deployments d join flow_versions v on v.id=d.flow_version_id join environments e on e.id=d.environment_id order by d.deployed_at")])
    print("connection configs (env -> base_dir leaf):", sorted((e, json.loads(s)["base_dir"].replace("\\", "/").split("/")[-1]) for e, s in db.execute(
        "select e.code, c.settings from connection_environment_configs c join environments e on e.id=c.environment_id")))
    print("promotion audit actions:", sorted({a for (a,) in db.execute("select action from audit_events where action like 'flow.promote' or action like 'promotion.%'")}))
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

import csv, os, subprocess, sys, time
from pathlib import Path
import httpx
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
work = SP / "pv"; work.mkdir(exist_ok=True)
for f in work.glob("pv.db*"): f.unlink()
data = work / "data"; data.mkdir(exist_ok=True)
with open(data / "emp.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["emp_id", "name", "dept_id", "salary"])
    for i in range(1, 251): w.writerow([i, f"emp{i}", [10, 20, 30][i % 3], "" if i == 7 else 1000 + i])
with open(data / "dept.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["dept_id", "dept_name"]); w.writerows([[10, "Eng"], [20, "Ops"]])
import cryptography.fernet as F
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'pv.db').as_posix()}", "UDI_JWT_SECRET": "pv-secret-" * 5,
       "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(), "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8011"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8011"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8011/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8011/api/v1", timeout=30)
    c.headers["Authorization"] = "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]
    c.post("/connections", json={"code": "files", "name": "Files", "connector_type": "csv"})
    c.put("/connections/files/environments/DEV", json={"settings": {"base_dir": str(data)}})
    for email, role, pw in (("designer@acme.com", "Designer", "granite-willow-pass-7"), ("viewer@acme.com", "Viewer", "quartz-meadow-pass-9")):
        uid = c.post("/users", json={"email": email, "password": pw}).json()["id"]
        assert c.post(f"/users/{uid}/roles", json={"role": role, "environment": "DEV"}).status_code == 201
    pos = {"emp": (40, 40), "dept": (40, 260), "j": (300, 140), "m": (560, 40), "v": (560, 240), "t_hdr": (820, 40), "t_sal": (820, 240)}
    flow = {"nodes": [
        {"id": "emp", "type": "source", "config": {"connection": "files", "object": "emp.csv"}},
        {"id": "dept", "type": "source", "config": {"connection": "files", "object": "dept.csv"}},
        {"id": "j", "type": "join", "config": {"type": "left", "left_keys": ["dept_id"], "right_keys": ["dept_id"], "right_prefix": "right_"}},
        {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "emp_id"}, {"target": "name", "expr": "upper(name)"},
            {"target": "dept", "expr": "coalesce(dept_name, 'UNKNOWN')"}, {"target": "bonus", "expr": "int(salary) * 2"}]}},
        {"id": "v", "type": "validate", "config": {"rules": [{"field": "salary", "kind": "required"}]}},
        {"id": "t_hdr", "type": "target", "config": {"connection": "files", "object": "h.csv", "columns": ["name", "id", "dept"], "key": ["id"]}},
        {"id": "t_sal", "type": "target", "config": {"connection": "files", "object": "s.csv", "key": ["emp_id"]}}],
        "edges": [{"source": "emp", "target": "j", "target_port": "left"}, {"source": "dept", "target": "j", "target_port": "right"},
                  {"source": "j", "target": "m"}, {"source": "m", "target": "t_hdr"}, {"source": "j", "target": "v"}, {"source": "v", "target": "t_sal"}],
        "ui": {"positions": {k: {"x": x, "y": y} for k, (x, y) in pos.items()}}}
    assert c.post("/flows", json={"code": "pvflow", "name": "pvflow", "definition": flow}).status_code == 201
    r = subprocess.run(["node", str(SP / "pv_ui.mjs"), str(SP)], cwd=SP, capture_output=True, text=True, timeout=240)
    print(r.stdout, r.stderr[-1800:])
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

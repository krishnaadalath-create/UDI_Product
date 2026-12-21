"""Real-Chrome E2E for schema-aware mapping suggestions. Usage: python suggestions_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import csv, json, os, subprocess, sys, time
from pathlib import Path
import httpx
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # predates nothing here; licensing is not what this E2E tests
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
import cryptography.fernet as F
work = SP / "sg"; work.mkdir(exist_ok=True)
for f in work.glob("s.db*"): f.unlink()
PW = "mp-zebra-orbit-pass-1"
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 's.db').as_posix()}", "UDI_JWT_SECRET": "sg-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_API_URL": "http://127.0.0.1:8022", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8022"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8022/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8022/api/v1", timeout=60)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    d = work / "data"; d.mkdir(exist_ok=True)
    for f in d.glob("*"): f.unlink()
    with open(d / "people.csv", "w", newline="") as f:
        csv.writer(f).writerows([["emp_id", "FirstName", "dept", "salary", "notes_internal"], ["1", "Ann", "Eng", "5000.5", "x"], ["2", "Bob", "Ops", "4000.25", "y"]])
    with open(d / "hr_target.csv", "w", newline="") as f:  # the target layout that already exists (one example row so types are inferred)
        csv.writer(f).writerows([["EmployeeId", "first_name", "Department", "salary", "comment"], ["9", "Zed", "X", "7", "n/a"]])
    assert c.post("/connections", json={"code": "files", "name": "Files", "connector_type": "csv"}, headers=H).status_code == 201
    assert c.put("/connections/files/environments/DEV", json={"settings": {"base_dir": str(d)}}, headers=H).status_code == 200
    def flow(code, target):
        return {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "people.csv"}}, {"id": "m", "type": "map", "config": {"mappings": [], "keep_unmapped": False}},
                          {"id": "t", "type": "target", "config": {"connection": "files", "object": target}}], "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    for code, target in (("hr", "hr_target.csv"), ("hr_new", "brand_new.csv")):
        assert c.post("/flows", json={"code": code, "name": code, "definition": flow(code, target)}, headers=H).status_code == 201
    u = c.post("/users", json={"email": "vic@acme.com", "password": PW + "!"}, headers=H).json()["id"]
    assert c.post(f"/users/{u}/roles", json={"role": "Viewer", "environment": None}, headers=H).status_code == 201
    r = subprocess.run(["node", str(SP / "suggestions_ui.mjs"), str(SP), json.dumps({"pw": PW, "pw2": PW + "!"})], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1800:])
    print("target file after the run:")
    print((d / "hr_target.csv").read_text())
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

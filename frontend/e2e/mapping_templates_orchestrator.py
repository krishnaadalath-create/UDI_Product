"""Real-Chrome E2E for mapping templates. Usage: python mapping_templates_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import json, os, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
import cryptography.fernet as F
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
work = SP / "mt"; work.mkdir(exist_ok=True)
for f in work.glob("t.db*"): f.unlink()
files = work / "files"; files.mkdir(exist_ok=True)
for f in files.glob("*"): f.unlink()
(files / "emp.csv").write_text("id,name\n1,ann\n2,bob\n")
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 't.db').as_posix()}", "UDI_JWT_SECRET": "mt-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8018", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8018"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8018/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8018/api/v1", timeout=30)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]}
    def ok(r): assert r.status_code < 300, r.text; return r
    ok(c.post("/connections", json={"code": "files", "name": "Files", "connector_type": "csv"}, headers=H))
    ok(c.put("/connections/files/environments/DEV", json={"settings": {"base_dir": str(files)}}, headers=H))
    flow = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}},
                      {"id": "m", "type": "map", "config": {"mappings": []}},
                      {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}],
            "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}], "ui": {}}
    ok(c.post("/flows", json={"code": "emp", "name": "Employees", "definition": flow}, headers=H))
    r = subprocess.run(["node", str(SP / "mapping_templates_ui.mjs"), str(SP), json.dumps({"pw": "mp-zebra-orbit-pass-1"})], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1800:])
    print("out.csv on disk:", (files / "out.csv").read_text().replace("\n", " | ") if (files / "out.csv").exists() else "MISSING")
    pub = [a for a in ok(c.get("/audit?action=flow.publish", headers=H)).json()["items"]]
    print("publish audit templates:", pub[0]["detail"].get("templates") if pub else None)
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

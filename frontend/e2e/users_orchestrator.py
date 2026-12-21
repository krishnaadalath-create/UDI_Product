"""Real-Chrome E2E for user and role administration. Usage: python users_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import json, os, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
import cryptography.fernet as F
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
work = SP / "us"; work.mkdir(exist_ok=True)
for f in work.glob("u.db*"): f.unlink()
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'u.db').as_posix()}", "UDI_JWT_SECRET": "us-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8017", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8017"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8017/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    r = subprocess.run(["node", str(SP / "users_ui.mjs"), str(SP), json.dumps({"pw": "mp-zebra-orbit-pass-1"})], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1800:])
    c = httpx.Client(base_url="http://127.0.0.1:8017/api/v1", timeout=30)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]}
    acts = [a["action"] for a in c.get("/audit?limit=200", headers=H).json()["items"]]
    print("audit actions seen by the server:", sorted({a for a in acts if a.startswith(("user.", "auth.change"))}))
    import sqlite3
    d = sqlite3.connect(work / "u.db"); dump = " ".join(str(x) for t in ("audit_events", "users") for x in d.execute(f"select * from {t}"))
    print("any password in users/audit tables:", any(p in dump for p in ("Zq-first-", "Second-passphrase", "Third-passphrase")))
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

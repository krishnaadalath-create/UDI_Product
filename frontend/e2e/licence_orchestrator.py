"""Real-Chrome E2E for licensing, with enforcement ON and licences issued by the real vendor CLI (python -m udi.licensing).
Usage: python licence_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import csv, json, os, shutil, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
import cryptography.fernet as F
work = SP / "lic"; work.mkdir(exist_ok=True)
for sub in ("vendor", "attacker"): shutil.rmtree(work / sub, ignore_errors=True)
for f in list(work.glob("l.db*")) + list(work.glob("*.key")) + list(work.glob("*.txt")): f.unlink()
PW = "mp-zebra-orbit-pass-1"
def cli(*a):
    r = subprocess.run([sys.executable, "-m", "udi.licensing", *a], cwd=BACKEND, capture_output=True, text=True); assert r.returncode == 0, r.stderr; return r.stdout
cli("keygen", "--out", str(work / "vendor")); cli("keygen", "--out", str(work / "attacker"))
pub = (work / "vendor" / "licence_public.key").read_text().strip()
def issue(name, key, lid, connectors, envs=3, workers=1, days=365):
    cli("issue", "--key", str(work / key / "licence_private.key"), "--org-code", "acme", "--licensee", "Acme Corp", "--domain", "acme.com", "--environments", str(envs),
        "--workers", str(workers), "--connectors", connectors, "--days", str(days), "--licence-id", lid, "--out", str(work / name))
issue("wrong_key.txt", "attacker", "LIC-FORGED", "*")
issue("a.txt", "vendor", "LIC-2026-A", "csv")
time.sleep(1.2); issue("b.txt", "vendor", "LIC-2026-B", "rest", days=20)  # a later renewal that drops csv and is near expiry
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'l.db').as_posix()}", "UDI_JWT_SECRET": "lic-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_API_URL": "http://127.0.0.1:8020", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1",
       "UDI_LICENCE_PUBLIC_KEYS": pub, "UDI_LICENCE_ENFORCEMENT": "on"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8020"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8020/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    d = work / "data"; d.mkdir(exist_ok=True)
    with open(d / "emp.csv", "w", newline="") as f: csv.writer(f).writerows([["id", "name"], ["1", "ann"], ["2", "bob"]])
    cfg = {"pw": PW, "dir": str(d), "wrong": str(work / "wrong_key.txt"), "a": str(work / "a.txt"), "b": str(work / "b.txt")}
    r = subprocess.run(["node", str(SP / "licence_ui.mjs"), str(SP), json.dumps(cfg)], cwd=SP, capture_output=True, text=True, timeout=300)
    print(r.stdout, r.stderr[-1800:])
    import sqlite3
    db = sqlite3.connect(work / "l.db")
    dump = " ".join(str(x) for t in ("audit_events",) for x in db.execute(f"select * from {t}"))
    print("licence text appears in audit events:", "UDI-LIC1" in dump)
    print("audit licence actions:", [a for (a,) in db.execute("select action from audit_events where action like 'licence.%' order by at")])
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

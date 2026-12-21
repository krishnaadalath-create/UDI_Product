import json, os, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
sys.path.insert(0, str(BACKEND)); sys.path.insert(0, str(BACKEND / "tests"))
from api_fake import FakeApi
from sftp_fake import FakeSftp
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
work = SP / "cn"; work.mkdir(exist_ok=True)
for f in work.glob("c.db*"): f.unlink()
files = work / "files"; files.mkdir(exist_ok=True)
for f in files.glob("*"): f.unlink()
root = work / "sftproot"
for d in ("in", "out"):
    (root / d).mkdir(parents=True, exist_ok=True)
    for f in (root / d).glob("*"): f.unlink()
(root / "in" / "emp_1.csv").write_text("id,name\n1,ann\n2,bob\n3,cy\n"); (root / "in" / "emp_2.csv").write_text("id,name\n4,di\n5,ed\n")
TOKEN = "TOK-live-9f8e7d6c5b"
DATA = [{"id": i, "name": f"emp{i}", "dept": {"code": f"D{i % 2}"}} for i in range(1, 11)]
def h(r):
    if r.headers.get("authorization") != f"Bearer {TOKEN}": return 401, {}, {"error": "unauthorised"}
    off, lim = int(r.query.get("offset", 0)), int(r.query.get("limit", 100))
    return 200, {}, {"data": DATA[off:off + lim]}
rest = FakeApi(h); sftp = FakeSftp(root)
import cryptography.fernet as F
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'c.db').as_posix()}", "UDI_JWT_SECRET": "cn-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8014", "UDI_POLL_SECONDS": "0.3",
       "UDI_ALLOW_LOOPBACK_CONNECTORS": "1", "UDI_ALLOW_HTTP_CONNECTORS": "1", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8014"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8014/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    start([sys.executable, "-m", "udi.worker"], BACKEND, "worker")
    cfg = {"restBase": rest.base, "token": TOKEN, "filesDir": str(files).replace("\\", "/"), "sftpPort": sftp.port, "fingerprint": sftp.fingerprint, "sftpRoot": str(root).replace("\\", "/")}
    r = subprocess.run(["node", str(SP / "conn_ui.mjs"), str(SP), json.dumps(cfg)], cwd=SP, capture_output=True, text=True, timeout=420)
    print(r.stdout, r.stderr[-1800:])
    print("REST requests seen by the live API:", len(rest.requests), "| unique auth headers:", sorted({q.headers.get("authorization", "")[:14] for q in rest.requests}))
finally:
    rest.close(); sftp.close()
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

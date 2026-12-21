"""Real-Chrome E2E for security hardening: single sign-on (OpenID Connect against a configurable mock provider), sessions and sign-out, lockout and unlock.
Real API process + vite + Chrome; the identity provider is tests/mock_idp.py running in THIS process, so the orchestrator can switch it to a hostile mode between phases.
Usage: python security_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import json, os, shutil, sqlite3, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
sys.path.insert(0, str(BACKEND)); sys.path.insert(0, str(BACKEND / "tests"))
import cryptography.fernet as F
from mock_idp import MockIdp
os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")
work = SP / "sec"; work.mkdir(exist_ok=True)
for f in work.glob("s.db*"): f.unlink()
PW = "mp-zebra-orbit-pass-1"; DANA = "violet-harbor-lantern-77"
idp = MockIdp(8035, client_secret="e2e-client-secret-value").start()
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 's.db').as_posix()}", "UDI_JWT_SECRET": "sec-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_API_URL": "http://127.0.0.1:8026", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1",
       "UDI_ALLOW_PRIVATE_DESTINATIONS": "1", "UDI_LOGIN_ATTEMPTS_PER_MINUTE": "50"}  # the mock identity provider is on loopback
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
def phase(name, **extra):
    cfg = {"pw": PW, "dana": DANA, "issuer": idp.issuer, "secret": idp.client_secret, "client_id": idp.client_id, **extra}
    r = subprocess.run(["node", str(SP / "security_ui.mjs"), str(SP), name, json.dumps(cfg)], cwd=SP, capture_output=True, text=True, timeout=300)
    print(f"--- phase: {name}\n{r.stdout}{r.stderr[-1500:]}")
    return r.returncode == 0
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8026"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8026/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8026/api/v1", timeout=60)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    u = c.post("/users", json={"email": "dana@acme.com", "display_name": "Dana", "password": DANA}, headers=H).json()["id"]
    assert c.post(f"/users/{u}/roles", json={"role": "Designer", "environment": None}, headers=H).status_code == 201
    ok = phase("setup")
    ok = phase("signin") and ok
    idp.mode = "bad_nonce"; ok = phase("tampered") and ok
    idp.mode = "ok"; ok = phase("lockout") and ok
    ok = phase("revoke") and ok
    db = sqlite3.connect(work / "s.db")
    print("audit:", sorted({a for (a,) in db.execute("select action from audit_events where action like 'auth.%' or action like 'sso.%' or action like 'user.unlock%'")}))
    print("client secret present in any audit row or provider row:", any(idp.client_secret in str(r) for t in ("audit_events", "sso_providers") for r in db.execute(f"select * from {t}")))
    print("ALL PHASES OK" if ok else "SOME PHASE FAILED")
finally:
    idp.stop()
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

"""API load test against a REAL server process (uvicorn) on a file SQLite database, seeded with realistic volumes. Measures throughput and latency percentiles per
endpoint at several client concurrencies, and counts errors. Usage: python perf/bench_api.py <scratch-dir> [--flows 300] [--runs 20000] [--workers 1] [--secs 8]
Numbers are for THIS machine, SQLite and loopback: they show scaling behaviour and bottlenecks, not what a PostgreSQL deployment on other hardware would do."""
import argparse, json, os, statistics, subprocess, sys, threading, time
from pathlib import Path
import httpx
ap = argparse.ArgumentParser(); ap.add_argument("scratch"); ap.add_argument("--flows", type=int, default=300); ap.add_argument("--runs", type=int, default=20000)
ap.add_argument("--workers", type=int, default=1); ap.add_argument("--secs", type=float, default=8); ap.add_argument("--port", type=int, default=8040); ap.add_argument("--only", default="")
a = ap.parse_args()
ROOT = Path(__file__).resolve().parent.parent; BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))
import cryptography.fernet as F
work = Path(a.scratch) / "api"; work.mkdir(parents=True, exist_ok=True)
for f in work.glob("p.db*"): f.unlink()
PW = "perf-zebra-orbit-pass-1"
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'p.db').as_posix()}", "UDI_JWT_SECRET": "perf-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_LICENCE_ENFORCEMENT": "off", "UDI_LOGIN_ATTEMPTS_PER_MINUTE": "100000", "UDI_ARTIFACT_DIR": str(work / "art"), "PYTHONUNBUFFERED": "1"}
def sh(*x): subprocess.run([sys.executable, "-m", *x], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", str(a.port), "--workers", str(a.workers), "--log-level", "warning"], cwd=BACKEND, env=env,
                       stdout=open(work / "server.log", "w"), stderr=subprocess.STDOUT)
BASE = f"http://127.0.0.1:{a.port}"
try:
    for _ in range(80):
        try:
            if httpx.get(BASE + "/healthz").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url=BASE + "/api/v1", timeout=60)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    # ---- seed: flows through the API, runs straight into the execution store
    flow = {"chunk_size": 100, "nodes": [{"id": "s", "type": "source", "config": {"connection": "src", "object": "a.csv"}},
                                         {"id": "t", "type": "target", "config": {"connection": "src", "object": "b.csv"}}], "edges": [{"source": "s", "target": "t"}]}
    c.post("/connections", json={"code": "src", "name": "Src", "connector_type": "csv"}, headers=H)
    t0 = time.time()
    for i in range(a.flows): c.post("/flows", json={"code": f"flow-{i:04d}", "name": f"Flow {i}", "definition": flow}, headers=H)
    print(f"seeded {a.flows} flows in {time.time() - t0:.1f}s")
    import sqlalchemy as sa
    from udi.engine.store import Store
    eng = sa.create_engine(env["UDI_DATABASE_URL"]); org = eng.connect().execute(sa.text("select id from organizations")).scalar()
    st = Store(eng, create_tables=False); t0 = time.time()
    ids = [st.create_run(f"flow-{i % max(1, a.flows):04d}", 1, "{}", ["t"], environment_code="DEV", org_id=org, status="SUCCEEDED") for i in range(a.runs)]
    print(f"seeded {a.runs:,} execution runs in {time.time() - t0:.1f}s"); eng.dispose()

    def hit(method, path, **kw): return httpx.Request(method, BASE + "/api/v1" + path, headers=H, **kw)
    PHASES = [("GET /healthz (no auth, no DB)", lambda: ("GET", BASE + "/healthz", {}, None)),
              ("GET /me (auth + permissions)", lambda: ("GET", BASE + "/api/v1/me", H, None)),
              (f"GET /flows ({a.flows} flows)", lambda: ("GET", BASE + "/api/v1/flows", H, None)),
              (f"GET /executions ({a.runs:,} runs)", lambda: ("GET", BASE + "/api/v1/executions?limit=50", H, None)),
              ("GET /dashboard (24h)", lambda: ("GET", BASE + "/api/v1/dashboard?hours=24", H, None)),
              ("POST /auth/login (scrypt)", lambda: ("POST", BASE + "/api/v1/auth/login", {}, {"email": "admin@acme.com", "password": PW}))]
    def load(make, conc, secs):
        lat, errs, lock, stop = [], [], threading.Lock(), time.time() + secs
        def worker():
            with httpx.Client(timeout=60) as cl:
                while time.time() < stop:
                    m, u, h, j = make(); t = time.perf_counter()
                    try:
                        r = cl.request(m, u, headers=h, json=j); ok = r.status_code < 400
                    except Exception as e: ok, r = False, None; errs.append(type(e).__name__)
                    d = time.perf_counter() - t
                    with lock:
                        lat.append(d)
                        if not ok and r is not None: errs.append(f"HTTP {r.status_code}")
        ts = [threading.Thread(target=worker) for _ in range(conc)]; t0 = time.time(); [t.start() for t in ts]; [t.join() for t in ts]
        wall = time.time() - t0; lat.sort(); n = len(lat)
        pc = lambda p: lat[min(n - 1, int(n * p))] * 1000 if n else float("nan")
        return n / wall, pc(.5), pc(.95), pc(.99), len(errs), (errs[:1] or [""])[0]
    print(f"\nserver: uvicorn, {a.workers} process(es); {a.secs:.0f}s per cell")
    print(f"{'endpoint':<34}{'clients':>8}{'req/s':>9}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}{'errors':>8}")
    for name, make in PHASES:
        if a.only and a.only.lower() not in name.lower(): continue
        for conc in (1, 16, 64):
            if name.startswith("POST /auth") and conc > 16: continue
            rps, p50, p95, p99, ne, e1 = load(make, conc, a.secs)
            print(f"{name:<34}{conc:>8}{rps:>9.0f}{p50:>9.1f}{p95:>9.1f}{p99:>9.1f}{ne:>8} {e1}")
    sessions = httpx.Client(base_url=BASE + "/api/v1", timeout=60).get("/auth/sessions", headers=H).json()
    print(f"\nsessions table rows created by the login phase are all live sessions: {len(sessions['items']):,}")
finally:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(srv.pid)], capture_output=True)

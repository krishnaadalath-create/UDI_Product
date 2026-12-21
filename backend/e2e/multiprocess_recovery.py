# Manual multi-process E2E (Windows: uses taskkill). API + 2 workers + SQL queue; kills a worker mid-run, then verifies
# recovery, pause/resume, cancel and exact row counts. Usage: python e2e/multiprocess_recovery.py <scratch-dir> <backend-dir>
import csv, os, subprocess, sys, time, json
from pathlib import Path
import httpx

SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2])
work = SP / "mp"; work.mkdir(exist_ok=True)
for f in work.glob("mp.db*"): f.unlink()
data = work / "data"; data.mkdir(exist_ok=True)
N = 400_000
with open(data / "big.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["id", "val"])
    for i in range(1, N + 1): w.writerow([i, f"v{i}"])
for f in data.glob("out.csv*"): f.unlink()

import cryptography.fernet as F
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'mp.db').as_posix()}", "UDI_JWT_SECRET": "mp-secret-" * 5,
       "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(), "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1",
       "UDI_LEASE_SECONDS": "6", "UDI_POLL_SECONDS": "0.3", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head")
sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = {}
def start(name, *mod):
    procs[name] = subprocess.Popen([sys.executable, "-m", *mod], cwd=BACKEND, env=env,
                                   stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT)
try:
    start("api", "uvicorn", "udi.api.main:app", "--port", "8010")
    c = httpx.Client(base_url="http://127.0.0.1:8010/api/v1", timeout=30)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8010/healthz").status_code == 200: break
        except Exception: time.sleep(0.5)
    start("w1", "udi.worker"); start("w2", "udi.worker")
    tok = c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]
    c.headers["Authorization"] = "Bearer " + tok
    assert c.post("/connections", json={"code": "files", "name": "f", "connector_type": "csv"}).status_code == 201
    r = c.put("/connections/files/environments/DEV", json={"settings": {"base_dir": str(data)}, "secrets": {"api_note": "cross-process-secret"}})
    assert r.status_code == 200, r.text
    flow = {"chunk_size": 2000, "nodes": [
        {"id": "s", "type": "source", "config": {"connection": "files", "object": "big.csv"}},
        {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"}, {"target": "double", "expr": "int(id) * 2"}]}},
        {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}],
        "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    assert c.post("/flows", json={"code": "big", "name": "big", "definition": flow}).status_code == 201
    assert c.post("/flows/big/publish").status_code == 200
    assert c.post("/flows/big/versions/1/deployments", json={"environment": "DEV"}).status_code == 201

    def get(rid): return c.get(f"/executions/{rid}").json()
    def wait(rid, pred, timeout=180, label=""):
        t0 = time.time()
        while time.time() - t0 < timeout:
            d = get(rid)
            if pred(d): return d
            time.sleep(0.25)
        raise SystemExit(f"TIMEOUT waiting for {label}: {json.dumps(get(rid))[:400]}")
    def verify(label):
        with open(data / "out.csv", newline="") as f:
            ids = [int(r["id"]) for r in csv.DictReader(f)]
        ok = ids == list(range(1, N + 1))
        print(f"  [{label}] out.csv rows={len(ids)} sequential-unique={ok}")
        assert ok, "duplicate / missing / reordered rows!"

    # ---------- 1. API returns immediately; a worker picks it up
    t0 = time.time(); r = c.post("/executions", json={"flow": "big", "version": 1, "environment": "DEV"})
    rid = r.json()["id"]
    print(f"1. POST /executions -> {r.status_code} {r.json()['status']} in {time.time()-t0:.2f}s (run {rid[:8]})")
    assert r.status_code == 202 and r.json()["status"] == "QUEUED"
    d = wait(rid, lambda d: d["status"] == "RUNNING", label="RUNNING")
    print("   worker picked it up; status RUNNING")

    # ---------- 2. hard-kill the worker mid-run
    d = wait(rid, lambda d: d["targets"]["t"]["records_written"] >= 40000, label="progress>=40000")
    wk = c.get("/system/workers").json()
    holder = next(w for w in wk["workers"] if w["current_run"] == rid)
    written = d["targets"]["t"]["records_written"]
    subprocess.run(["taskkill", "/F", "/PID", str(holder["pid"])], capture_output=True)
    print(f"2. killed worker {holder['id']} (pid {holder['pid']}) with taskkill /F at {written} records written")
    t_kill = time.time()
    d = wait(rid, lambda d: d["status"] in ("SUCCEEDED", "FAILED"), timeout=240, label="recovery")
    print(f"   recovered by another worker after {time.time()-t_kill:.1f}s -> {d['status']}; attempts={d['targets']['t']['attempts']}, "
          f"records_written={d['targets']['t']['records_written']}")
    assert d["status"] == "SUCCEEDED" and d["targets"]["t"]["attempts"] >= 2
    assert d["targets"]["t"]["records_written"] == N
    verify("after kill -9 recovery")
    wk = c.get("/system/workers").json()
    print("   workers:", [(w["id"].split("-")[-1], w["alive"], w["jobs_done"]) for w in wk["workers"]], "queue:", wk["queue"])

    # ---------- 3. pause / resume across processes; second run overwrites (no append)
    rid2 = c.post("/executions", json={"flow": "big", "version": 1, "environment": "DEV"}).json()["id"]
    wait(rid2, lambda d: d["targets"]["t"]["records_written"] >= 20000, label="progress2")
    pr = c.post(f"/executions/{rid2}/pause"); assert pr.status_code == 202
    d = wait(rid2, lambda d: d["status"] == "PAUSED", label="PAUSED")
    mid = d["targets"]["t"]["records_written"]
    time.sleep(2); assert get(rid2)["targets"]["t"]["records_written"] == mid, "kept writing while paused!"
    print(f"3. paused at {mid} records; stayed paused (no writes for 2s)")
    assert c.post(f"/executions/{rid2}/resume").status_code == 202
    d = wait(rid2, lambda d: d["status"] == "SUCCEEDED", timeout=240, label="resume")
    assert d["targets"]["t"]["records_written"] == N
    verify("after pause/resume + overwrite of previous run")

    # ---------- 4. cancel
    rid3 = c.post("/executions", json={"flow": "big", "version": 1, "environment": "DEV"}).json()["id"]
    wait(rid3, lambda d: d["targets"]["t"]["records_written"] >= 10000, label="progress3")
    assert c.post(f"/executions/{rid3}/cancel").status_code == 202
    d = wait(rid3, lambda d: d["status"] == "CANCELLED", label="CANCELLED")
    print(f"4. cancelled at {d['targets']['t']['records_written']} records; target status {d['targets']['t']['status']}")
    print("ALL MULTI-PROCESS CHECKS PASSED")
finally:
    for p in procs.values():
        if p.poll() is None: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

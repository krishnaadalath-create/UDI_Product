"""Large file upload / download through the real API, tracking the SERVER process's peak memory (does it buffer the file?).
Usage: python perf/bench_upload.py <scratch-dir> [size_mb ...]"""
import hashlib, os, subprocess, sys, threading, time
from pathlib import Path
import httpx, psutil
ROOT = Path(__file__).resolve().parent.parent; BACKEND = ROOT / "backend"
work = Path(sys.argv[1]) / "upl"; work.mkdir(parents=True, exist_ok=True)
SIZES = [int(x) for x in sys.argv[2:]] or [50, 200]
import cryptography.fernet as F
for f in work.glob("u.db*"): f.unlink()
PW = "perf-zebra-orbit-pass-1"
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'u.db').as_posix()}", "UDI_JWT_SECRET": "perf-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_LICENCE_ENFORCEMENT": "off", "UDI_ARTIFACT_DIR": str(work / "art"), "UDI_UPLOAD_MAX_MB": "500", "PYTHONUNBUFFERED": "1"}
def sh(*x): subprocess.run([sys.executable, "-m", *x], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8041", "--log-level", "warning"], cwd=BACKEND, env=env, stdout=open(work / "s.log", "w"), stderr=subprocess.STDOUT)
BASE = "http://127.0.0.1:8041"
try:
    for _ in range(80):
        try:
            if httpx.get(BASE + "/healthz").status_code == 200: break
        except Exception: time.sleep(0.5)
    H = {"Authorization": "Bearer " + httpx.post(BASE + "/api/v1/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    p = psutil.Process(srv.pid); base = p.memory_info().rss; peak = [base]; stop = [False]
    def sample():
        while not stop[0]: peak[0] = max(peak[0], p.memory_info().rss); time.sleep(0.02)
    threading.Thread(target=sample, daemon=True).start()
    print(f"server idle RSS {base / 2**20:.0f} MB")
    for mb in SIZES:
        src = work / f"big{mb}.csv"
        with open(src, "w", newline="") as f:
            f.write("id,name,note\n"); line = "x" * 60
            for i in range(mb * 1024 * 1024 // 75): f.write(f"{i},name{i},{line}\n")
        sha = hashlib.sha256(src.read_bytes()).hexdigest(); size = src.stat().st_size
        peak[0] = p.memory_info().rss; t0 = time.perf_counter()
        with open(src, "rb") as fh:
            r = httpx.post(BASE + "/api/v1/files", headers=H, data={"environment": "DEV"}, files={"file": (f"big{mb}.csv", fh, "text/csv")}, timeout=600)
        up = time.perf_counter() - t0; up_peak = peak[0]
        ok = r.status_code == 201
        print(f"{mb:>4} MB upload: HTTP {r.status_code} in {up:5.1f}s ({size / 2**20 / up:5.0f} MB/s), server peak RSS {up_peak / 2**20:.0f} MB (+{(up_peak - base) / 2**20:.0f})" + ("" if ok else f"  {r.text[:150]}"))
        if not ok: continue
        fid = r.json()["id"]; peak[0] = p.memory_info().rss; t0 = time.perf_counter(); h = hashlib.sha256(); n = 0
        with httpx.stream("GET", f"{BASE}/api/v1/files/{fid}/download", headers=H, timeout=600) as d:
            for chunk in d.iter_bytes(1 << 20): h.update(chunk); n += len(chunk)
        dl = time.perf_counter() - t0
        print(f"{mb:>4} MB download: {dl:5.1f}s ({n / 2**20 / dl:5.0f} MB/s), identical bytes: {h.hexdigest() == sha}, server peak RSS {peak[0] / 2**20:.0f} MB (+{(peak[0] - base) / 2**20:.0f})")
        src.unlink()
    stop[0] = True
finally:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(srv.pid)], capture_output=True)

import csv, json, os, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
sys.path.insert(0, str(BACKEND)); sys.path.insert(0, str(BACKEND / "tests"))
from fusion_sim import FusionSim
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # these E2Es predate licensing; the licence E2E runs with enforcement ON
work = SP / "fu"; work.mkdir(exist_ok=True)
for f in work.glob("f.db*"): f.unlink()
files = work / "files"; files.mkdir(exist_ok=True)
art = work / "artifacts"
import shutil; shutil.rmtree(art, ignore_errors=True)
with open(files / "inv.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["id", "num", "dt", "amt"])
    for i in range(1, 8): w.writerow([i, f"INV-{i}", "2026-12-31", f"{i}.25"])
sim = FusionSim()
import cryptography.fernet as F
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'f.db').as_posix()}", "UDI_JWT_SECRET": "fu-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": "mp-zebra-orbit-pass-1", "UDI_API_URL": "http://127.0.0.1:8015", "UDI_POLL_SECONDS": "0.3", "PYTHONUNBUFFERED": "1",
       "UDI_ALLOW_LOOPBACK_CONNECTORS": "1", "UDI_ALLOW_HTTP_CONNECTORS": "1", "UDI_ARTIFACT_DIR": str(art)}
S3 = os.environ.get("UDI_E2E_S3") == "1"   # run the same scenario with artifacts in an S3-compatible object store (moto over real HTTP)
if S3:
    import socket, boto3
    from moto.server import ThreadedMotoServer
    with socket.socket() as _s: _s.bind(("127.0.0.1", 0)); s3port = _s.getsockname()[1]
    moto = ThreadedMotoServer(ip_address="127.0.0.1", port=s3port, verbose=False); moto.start()
    s3url = f"http://127.0.0.1:{s3port}"; BUCKET = "udi-e2e-artifacts"
    boto3.client("s3", endpoint_url=s3url, region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing").create_bucket(Bucket=BUCKET)
    env.update({"UDI_ARTIFACT_BACKEND": "s3", "UDI_S3_BUCKET": BUCKET, "UDI_S3_ENDPOINT": s3url, "UDI_S3_ALLOW_INSECURE": "1", "UDI_S3_PATH_STYLE": "1",
                "UDI_S3_PREFIX": "udi/dev", "UDI_S3_SSE": "AES256", "UDI_S3_ACCESS_KEY_ID": "testing", "UDI_S3_SECRET_ACCESS_KEY": "testing"})
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8015"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8015/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    start([sys.executable, "-m", "udi.worker"], BACKEND, "worker")
    c = httpx.Client(base_url="http://127.0.0.1:8015/api/v1", timeout=30)
    c.headers["Authorization"] = "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": "mp-zebra-orbit-pass-1"}).json()["access_token"]
    uid = c.post("/users", json={"email": "viewer@acme.com", "password": "quartz-meadow-pass-9"}).json()["id"]
    c.post(f"/users/{uid}/roles", json={"role": "Viewer", "environment": "DEV"})
    cfg = {"sim": sim.base, "filesDir": str(files).replace("\\", "/")}
    r = subprocess.run(["node", str(SP / "fusion_ui.mjs"), str(SP), json.dumps(cfg)], cwd=SP, capture_output=True, text=True, timeout=500)
    print(r.stdout, r.stderr[-2000:])
    if S3:
        r2 = subprocess.run(["node", str(SP / "storage_ui.mjs"), str(SP), json.dumps({"bucket": BUCKET})], cwd=SP, capture_output=True, text=True, timeout=120)
        print(r2.stdout, r2.stderr[-1200:])
        cl = boto3.client("s3", endpoint_url=s3url, region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing")
        objs = cl.list_objects_v2(Bucket=BUCKET).get("Contents", [])
        kinds = sorted({o["Key"].split("/")[2] for o in objs})
        print(f"object store holds {len(objs)} objects, all under udi/dev/: {all(o['Key'].startswith('udi/dev/') for o in objs)}; top-level kinds: {kinds}")
        sample = [o["Key"] for o in objs][:6]; print("sample keys:", sample)
        enc = {cl.head_object(Bucket=BUCKET, Key=o["Key"]).get("ServerSideEncryption") for o in objs}
        print("server-side encryption on every object:", enc, "| local artifact directory created:", art.exists())
        moto.stop()
    print(f"simulator saw: {len(sim.submissions)} submissions, {sim.polls} status polls; uploaded files: {[s['file_name'] for s in sim.submissions]}")
finally:
    sim.close()
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

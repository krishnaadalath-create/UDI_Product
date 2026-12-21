"""Real-Chrome E2E for file upload and management. Real API process + vite + Chrome. Files with awkward encodings/layouts, hostile uploads, a real scanner
protocol (a fake clamd speaking INSTREAM), a 15 MB upload, a flow that READS an uploaded file, byte-exact download, deletion and a read-only viewer.
Set UDI_E2E_S3=1 to keep the bytes in an S3-compatible object store (moto) instead of a local directory.
Usage: python files_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import csv, hashlib, io, json, os, shutil, subprocess, sys, time, zipfile
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
sys.path.insert(0, str(BACKEND)); sys.path.insert(0, str(BACKEND / "tests"))
import cryptography.fernet as F
from openpyxl import Workbook
from test_files_detect import FakeClamd
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # licensing is not what this E2E tests
work = SP / "fi"; work.mkdir(exist_ok=True)
for f in work.glob("f.db*"): f.unlink()
data = work / "samples"; shutil.rmtree(data, ignore_errors=True); data.mkdir()
out_dir = work / "out"; shutil.rmtree(out_dir, ignore_errors=True); out_dir.mkdir()
art = work / "artifacts"; shutil.rmtree(art, ignore_errors=True)
PW = "mp-zebra-orbit-pass-1"

# ---- the customer's files
rows = [["id", "nombre", "ciudad", "saldo"], ["1", "José", "Málaga", "1.250,5"], ["2", "Zoë", "Zürich", "NULL"], ["3", "Ana", "León", "300"], ["4", "Åsa", "Malmö", "N/A"], ["5", "Chen", "Taipei", ""]]
(data / "empleados.csv").write_bytes("\r\n".join(";".join(r) for r in rows).encode("cp1252") + b"\r\n")
(data / "duplicates.csv").write_text("id,name,name\n1,a,b\n2,c,d\n", encoding="utf-8")
wb = Workbook(); ws = wb.active; ws.title = "Staff"; ws.append(["id", "name", "hired"]); ws.append([1, "Ann", "2024-01-31"]); ws.append([2, "Bob", "2024-02-01"])
w2 = wb.create_sheet("Departments"); w2.append(["code", "title"]); [w2.append([f"D{i}", f"Dept {i}"]) for i in range(1, 5)]
wb.save(data / "staff.xlsx")
(data / "staff.json").write_text(json.dumps({"meta": {"n": 2}, "result": {"items": [{"id": 1, "who": {"name": "Ann"}}, {"id": 2, "who": {"name": "Bob"}}]}}), encoding="utf-8")
(data / "staff.xml").write_text('<?xml version="1.0"?><staff><person id="1"><name>Ann</name></person><person id="2"><name>Bob</name></person><meta>x</meta></staff>', encoding="utf-8")
(data / "run.exe").write_bytes(b"MZ\x90\x00" + b"\x00" * 100)
(data / "page.csv").write_text("<!DOCTYPE html><html><script>alert(1)</script></html>", encoding="utf-8")
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("[Content_Types].xml", "<x/>"); z.writestr("xl/workbook.xml", "<w/>"); z.writestr("xl/vbaProject.bin", "x")
(data / "macro.xlsx").write_bytes(buf.getvalue())
(data / "eicar.csv").write_text("id,note\n1,EICAR-STANDARD-TEST\n", encoding="utf-8")
with open(data / "big.csv", "w", newline="") as f:
    w = csv.writer(f); w.writerow(["id", "name", "note"])
    for i in range(400000): w.writerow([i, f"name-{i}", "x" * 20])
expected = {n: hashlib.sha256((data / n).read_bytes()).hexdigest() for n in ("empleados.csv", "big.csv")}

clam = FakeClamd()
S3 = os.environ.get("UDI_E2E_S3") == "1"
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'f.db').as_posix()}", "UDI_JWT_SECRET": "fi-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_API_URL": "http://127.0.0.1:8025", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1", "UDI_ARTIFACT_DIR": str(art),
       "UDI_SCAN_BACKEND": "clamd", "UDI_CLAMD_PORT": str(clam.port), "UDI_SCAN_REQUIRED": "1", "UDI_UPLOAD_MAX_MB": "50"}
if S3:
    import socket, boto3
    from moto.server import ThreadedMotoServer
    with socket.socket() as _s: _s.bind(("127.0.0.1", 0)); s3port = _s.getsockname()[1]
    moto = ThreadedMotoServer(ip_address="127.0.0.1", port=s3port, verbose=False); moto.start()
    s3url = f"http://127.0.0.1:{s3port}"
    boto3.client("s3", endpoint_url=s3url, region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing").create_bucket(Bucket="udi-files-e2e")
    env.update({"UDI_ARTIFACT_BACKEND": "s3", "UDI_S3_BUCKET": "udi-files-e2e", "UDI_S3_ENDPOINT": s3url, "UDI_S3_ALLOW_INSECURE": "1", "UDI_S3_PATH_STYLE": "1", "UDI_S3_PREFIX": "udi",
                "UDI_S3_SSE": "AES256", "UDI_S3_ACCESS_KEY_ID": "testing", "UDI_S3_SECRET_ACCESS_KEY": "testing"})
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8025"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8025/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8025/api/v1", timeout=120)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    u = c.post("/users", json={"email": "vic@acme.com", "password": PW + "!"}, headers=H).json()["id"]
    assert c.post(f"/users/{u}/roles", json={"role": "Viewer", "environment": None}, headers=H).status_code == 201
    # an integration that reads an uploaded file and writes a CSV
    assert c.post("/connections", json={"code": "uploads", "name": "Uploaded files", "connector_type": "managed_files"}, headers=H).status_code == 201
    assert c.put("/connections/uploads/environments/DEV", json={"settings": {}}, headers=H).status_code == 200
    assert c.post("/connections", json={"code": "out", "name": "Out", "connector_type": "csv"}, headers=H).status_code == 201
    assert c.put("/connections/out/environments/DEV", json={"settings": {"base_dir": str(out_dir)}}, headers=H).status_code == 200
    flow = {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": "uploads", "object": "empleados.csv"}},
                                       {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"}, {"target": "nombre", "expr": "upper(nombre)"}, {"target": "saldo", "source": "saldo"}]}},
                                       {"id": "t", "type": "target", "config": {"connection": "out", "object": "empleados_out.csv"}}], "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    assert c.post("/flows", json={"code": "ingest", "name": "Ingest", "definition": flow}, headers=H).status_code == 201
    assert c.post("/flows/ingest/publish", headers=H).status_code == 200
    assert c.post("/flows/ingest/versions/1/deployments", json={"environment": "DEV"}, headers=H).status_code == 201
    cfg = {"pw": PW, "pw2": PW + "!", "data": str(data), "expected": expected, "download": str(work / "downloaded.csv")}
    r = subprocess.run(["node", str(SP / "files_ui.mjs"), str(SP), json.dumps(cfg)], cwd=SP, capture_output=True, text=True, timeout=500)
    print(r.stdout, r.stderr[-1800:])
    print("OUTPUT of the integration:", (out_dir / "empleados_out.csv").read_text(encoding="utf-8").replace("\r", "").strip().replace("\n", " | ") if (out_dir / "empleados_out.csv").exists() else "(none)")
    print("downloaded file identical to the upload:", (work / "downloaded.csv").exists() and hashlib.sha256((work / "downloaded.csv").read_bytes()).hexdigest() == expected["empleados.csv"])
    import sqlite3
    db = sqlite3.connect(work / "f.db")
    print("files in the catalogue:", db.execute("select name, status, scan_status from managed_files order by uploaded_at").fetchall())
    print("audit:", sorted({a for (a,) in db.execute("select action from audit_events where action like 'file.%'")}))
    if S3:
        cl = boto3.client("s3", endpoint_url=s3url, region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing")
        objs = cl.list_objects_v2(Bucket="udi-files-e2e").get("Contents", [])
        print(f"object store holds {len(objs)} uploaded objects, all under udi/uploads/: {all(o['Key'].startswith('udi/uploads/') for o in objs)}; encrypted: {sorted({cl.head_object(Bucket='udi-files-e2e', Key=o['Key']).get('ServerSideEncryption') for o in objs})}; local artifact dir created: {art.exists()}")
        moto.stop()
    else:
        left = [p.relative_to(art).as_posix() for p in art.rglob("*") if p.is_file()] if art.exists() else []
        print("stored objects on disk (generated names only):", [x.split("/")[-2][:8] + "…/data" for x in left])
finally:
    clam.close()
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

"""Real-Chrome E2E for database sources, targets, lookups and exists-checks. Real API process + vite + Chrome.
Databases: SQLite files (source ERP and target warehouse) and a Microsoft Access file reached through Windows' own ODBC driver.
Usage: python database_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import ctypes, json, os, shutil, sqlite3, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
sys.path.insert(0, str(BACKEND))
import cryptography.fernet as F
work = SP / "dbe2e"; shutil.rmtree(work, ignore_errors=True); work.mkdir()
data = work / "data"; data.mkdir()
PW = "mp-zebra-orbit-pass-1"
erp, dw, acc = data / "erp.db", data / "dw.db", str(data / "legacy.accdb").replace("/", "\\")
with sqlite3.connect(erp) as c:
    c.executescript("""
      create table customers (cust_id integer primary key, code varchar(10) not null, name varchar(30));
      create table departments (dept_id integer primary key, name varchar(40));
      create table orders (order_id integer primary key, cust_code varchar(10), dept_id integer, amount numeric(8,2));
      insert into customers values (1,'C001','Ann'),(2,'C002','Bob'),(4,'C004','Dee'),(5,'C005','Eve');
      insert into departments values (10,'Sales'),(20,'Ops'),(30,'R&D');
      insert into orders values (1,'C001',10,5.5),(2,'C002',20,7),(3,'C999',10,1),(4,'C004',77,2),(5,'C005',30,0);
      create view big_orders as select order_id, amount from orders where amount > 2;""")
with sqlite3.connect(dw) as c:
    c.executescript("create table fact_orders (order_id integer primary key, customer_code varchar(10) not null, dept_name varchar(40), amount numeric(8,2));"
                    "insert into fact_orders values (2,'C002','OLD NAME',0);")
fn = ctypes.windll.ODBCCP32.SQLConfigDataSourceW
fn.argtypes = [ctypes.c_void_p, ctypes.c_ushort, ctypes.c_wchar_p, ctypes.c_void_p]
attrs = f"CREATE_DBV12={acc} General\0\0"; buf = ctypes.create_unicode_buffer(attrs, len(attrs) + 1)
assert fn(None, 1, "Microsoft Access Driver (*.mdb, *.accdb)", ctypes.cast(buf, ctypes.c_void_p))
import pyodbc
with pyodbc.connect(f"DRIVER={{Microsoft Access Driver (*.mdb, *.accdb)}};DBQ={acc};", autocommit=True) as c:
    c.execute("CREATE TABLE suppliers (sup_id INTEGER PRIMARY KEY, name VARCHAR(40))"); c.execute("INSERT INTO suppliers VALUES (1, 'Acme Parts')")

env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'udi.db').as_posix()}", "UDI_JWT_SECRET": "db-e2e-secret-" * 4, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_API_URL": "http://127.0.0.1:8027", "UDI_INLINE_WORKER": "1", "UDI_LICENCE_ENFORCEMENT": "off", "PYTHONUNBUFFERED": "1",
       "UDI_DATABASE_FILE_DIRS": str(data), "UDI_ARTIFACT_DIR": str(work / "art")}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8027"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(80):
        try:
            if httpx.get("http://127.0.0.1:8027/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8027/api/v1", timeout=60)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    # the flow skeleton (steps and wiring); every database setting is then made in the browser
    flow = {"chunk_size": 2, "nodes": [
        {"id": "src", "type": "source", "config": {"connection": "", "object": ""}},
        {"id": "v", "type": "validate", "config": {"rules": []}},
        {"id": "l", "type": "lookup", "config": {"keys": [], "ref_keys": [], "fields": [], "on_miss": "null"}},
        {"id": "m", "type": "map", "config": {"mappings": [{"target": "order_id", "source": "order_id"}, {"target": "customer_code", "source": "cust_code"},
                                                         {"target": "dept_name", "source": "dept_name"}, {"target": "amount", "source": "amount"}]}},
        {"id": "t", "type": "target", "config": {"connection": "", "object": ""}}],
        "edges": [{"source": "src", "target": "v"}, {"source": "v", "target": "l", "target_port": "main"}, {"source": "l", "target": "m"}, {"source": "m", "target": "t"}],
        "ui": {"positions": {"src": {"x": 40, "y": 60}, "v": {"x": 300, "y": 60}, "l": {"x": 560, "y": 60}, "m": {"x": 300, "y": 260}, "t": {"x": 560, "y": 260}}}}
    assert c.post("/flows", json={"code": "ordersdb", "name": "Orders to warehouse", "definition": flow}, headers=H).status_code == 201
    cfg = {"pw": PW, "erp": str(erp), "dw": str(dw), "acc": acc}
    r = subprocess.run(["node", str(SP / "database_ui.mjs"), str(SP), json.dumps(cfg)], cwd=SP, capture_output=True, text=True, timeout=600)
    print(r.stdout, r.stderr[-2500:])
    with sqlite3.connect(dw) as cc:
        print("warehouse after the run:", cc.execute("select order_id, customer_code, dept_name, amount from fact_orders order by order_id").fetchall())
    runs = c.get("/executions", headers=H).json()["items"]
    if runs:
        rid = runs[0]["id"]
        print("run:", runs[0]["status"], c.get(f"/executions/{rid}", headers=H).json()["targets"])
        print("row errors:", sorted((e["record_key"], e["code"]) for e in c.get(f"/executions/{rid}/errors", headers=H).json()["items"]))
    print("audit:", sorted({a["action"] for a in c.get("/audit?limit=200", headers=H).json()["items"] if a["action"].startswith(("connection", "flow", "execution"))}))
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

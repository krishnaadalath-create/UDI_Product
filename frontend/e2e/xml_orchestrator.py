"""Real-Chrome E2E for the XML connector. Real API + vite + Chrome. Usage: python xml_orchestrator.py <scratch> <backend-dir> <frontend-dir>"""
import csv, json, os, shutil, subprocess, sys, time
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); FRONT = Path(sys.argv[3])
sys.path.insert(0, str(BACKEND))
import cryptography.fernet as F
import os as _os; _os.environ.setdefault("UDI_LICENCE_ENFORCEMENT", "off")  # licensing is not what this E2E tests
work = SP / "xm"; work.mkdir(exist_ok=True)
for f in work.glob("x.db*"): f.unlink()
data = work / "data"; shutil.rmtree(data, ignore_errors=True); data.mkdir()
PW = "mp-zebra-orbit-pass-1"
(data / "staff.xml").write_text('<?xml version="1.0" encoding="UTF-8"?><staff><person id="1"><name>Ann &amp; Co</name><address type="home"><city>Oslo</city></address><phone>1</phone><phone>2</phone></person>'
                                '<person id="2"><name>Zoë</name><salary/></person><person id="3"><name>Cy</name><salary>4100.5</salary></person><meta>ignore me</meta></staff>', encoding="utf-8")
(data / "bomb.xml").write_text('<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><r><x>&b;</x><x>y</x></r>', encoding="utf-8")
with open(data / "people.csv", "w", newline="", encoding="utf-8") as f:
    csv.writer(f).writerows([["id", "name", "note"], ["1", "Ann", "a & b"], ["2", "Bob", ""], ["3", "Cy", "<x>"], ["4", "Dee", "ü"], ["5", "Eve", "z"]])
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'x.db').as_posix()}", "UDI_JWT_SECRET": "xm-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(),
       "UDI_ADMIN_PASSWORD": PW, "UDI_API_URL": "http://127.0.0.1:8026", "UDI_INLINE_WORKER": "1", "PYTHONUNBUFFERED": "1"}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
procs = []
def start(cmd, cwd, name, shell=False):
    procs.append(subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdout=open(work / f"{name}.log", "w"), stderr=subprocess.STDOUT))
try:
    start([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8026"], BACKEND, "api")
    start("npx vite --port 5173", FRONT, "vite", shell=True)
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8026/healthz").status_code == 200 and httpx.get("http://localhost:5173/").status_code == 200: break
        except Exception: time.sleep(0.5)
    c = httpx.Client(base_url="http://127.0.0.1:8026/api/v1", timeout=60)
    H = {"Authorization": "Bearer " + c.post("/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    assert c.post("/connections", json={"code": "csvc", "name": "CSV", "connector_type": "csv"}, headers=H).status_code == 201
    assert c.put("/connections/csvc/environments/DEV", json={"settings": {"base_dir": str(data)}}, headers=H).status_code == 200
    assert c.post("/connections", json={"code": "xmlc", "name": "XML files", "connector_type": "xml"}, headers=H).status_code == 201   # the node script finishes configuring it in the UI
    def flow(src, tgt, maps, sopt=None, topt=None):
        return {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": src[0], "object": src[1], **({"options": sopt} if sopt else {})}},
                                           {"id": "m", "type": "map", "config": {"mappings": maps}},
                                           {"id": "t", "type": "target", "config": {"connection": tgt[0], "object": tgt[1], **({"options": topt} if topt else {})}}], "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    flows = {"staff2csv": flow(("xmlc", "staff.xml"), ("csvc", "staff.csv"), [{"target": "id", "source": "@id"}, {"target": "who", "expr": "upper(name)"}, {"target": "city", "source": "address.city"}, {"target": "salary", "source": "salary"}]),
             "csv2xml": flow(("csvc", "people.csv"), ("xmlc", "people.xml"), [{"target": "@id", "source": "id"}, {"target": "name", "source": "name"}, {"target": "note", "source": "note"}], None, {"root": "people", "record": "person", "mode": "overwrite"}),
             "bomb": flow(("xmlc", "bomb.xml"), ("csvc", "bomb.csv"), [{"target": "v", "source": "x"}])}
    for code, d in flows.items():
        assert c.post("/flows", json={"code": code, "name": code, "definition": d}, headers=H).status_code == 201
    # csv2xml and bomb are published/deployed through the API once the node script has configured the XML connection (it signals by creating this file)
    r = subprocess.run(["node", str(SP / "xml_ui.mjs"), str(SP), json.dumps({"pw": PW, "dir": str(data)})], cwd=SP, capture_output=True, text=True, timeout=400)
    print(r.stdout, r.stderr[-1800:])
    from defusedxml.ElementTree import parse
    if (data / "people.xml").exists():
        root = parse(str(data / "people.xml")).getroot()
        print("PRODUCED people.xml is well-formed:", root.tag, [(p.get("id"), p.findtext("name"), p.findtext("note")) for p in root])
    print("PRODUCED staff.csv:", (data / "staff.csv").read_text(encoding="utf-8").replace("\r", "").strip().replace("\n", " | ") if (data / "staff.csv").exists() else "(none)")
    print("leftover scratch next to the output:", sorted(p.name for p in data.iterdir() if p.name.startswith("people.xml.")))
finally:
    for p in procs: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

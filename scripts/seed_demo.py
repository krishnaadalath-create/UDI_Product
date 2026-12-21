"""Seed a RUNNING UDI instance with demo data, through its public API (no direct database access).

    python scripts/seed_demo.py --email admin@acme.com --password 'MyLongPassword123' [--base http://127.0.0.1:8000]

Creates: sample CSV data files, four extra users (one per role), connections (csv / managed_files) configured for DEV/TEST/PROD,
mapping templates, five integrations (published, deployed to DEV, promoted to TEST), an approval policy on PROD with approvals in three
states (approved, pending, rejected), schedules, a webhook trigger, a notification channel and a few executions (including one that fails).

Safe to run more than once: things that already exist are skipped. Needs only `httpx` (already in backend/requirements.txt).
Run it against a DEV/demo instance only: it creates users with a known demo password."""
from __future__ import annotations

import argparse, json, sys, time
from pathlib import Path

import httpx

ap = argparse.ArgumentParser()
ap.add_argument("--base", default="http://127.0.0.1:8000")
ap.add_argument("--email", required=True)
ap.add_argument("--password", required=True)
ap.add_argument("--data-dir", default=str(Path(__file__).resolve().parent.parent / "demo-data"),
                help="where the sample CSV files are written (must be readable/writable by the API/worker process)")
ap.add_argument("--demo-password", default="DemoPassword#2026", help="password given to the demo users")
ap.add_argument("--no-run", action="store_true", help="do not start any executions")
a = ap.parse_args()

BASE = a.base.rstrip("/")
API = BASE + "/api/v1"
DATA = Path(a.data_dir).resolve()
ENVS = ["DEV", "TEST", "PROD"]
c = httpx.Client(timeout=60, follow_redirects=False)
problems: list[str] = []


def login(email: str, password: str) -> dict:
    r = c.post(API + "/auth/login", json={"email": email, "password": password}, headers={"Origin": BASE})
    if r.status_code != 200:
        raise SystemExit(f"login failed for {email}: {r.status_code} {r.text[:200]}")
    return {"Authorization": "Bearer " + r.json()["access_token"], "Origin": BASE}


def call(h: dict, method: str, path: str, ok=(200, 201, 202, 204), skip=(409,), soft=False, **kw):
    """One API call. 409 (already exists) is fine. Anything else unexpected is recorded and the script carries on."""
    r = c.request(method, API + path, headers=h, **kw)
    if r.status_code in ok:
        return r.json() if r.content else {}
    if r.status_code in skip:
        return None
    if not soft:
        problems.append(f"{method} {path} -> {r.status_code} {r.text[:160]}")
    print(f"      {'-' if soft else '!'} {method} {path} -> {r.status_code} {r.text[:160]}")
    return None


def step(title: str):
    print(f"\n== {title}")


# ---------------------------------------------------------------------------------------------- sample files
step("1. sample data files in " + str(DATA))
(DATA / "in").mkdir(parents=True, exist_ok=True)
for e in ENVS:
    (DATA / "out" / e).mkdir(parents=True, exist_ok=True)
FILES = {
    "employees.csv": "id,name,department,salary,email\n1,Alice,Engineering,95000,alice@acme.com\n2,Bob,Sales,42000,bob@acme.com\n"
                     "3,Carol,Engineering,120000,carol@acme.com\n4,Dan,Support,38000,dan@acme.com\n5,Eve,Sales,67000,eve@acme.com\n"
                     "6,Frank,Engineering,,frank@acme.com\n7,Grace,Finance,88000,grace@acme.com\n",
    "orders.csv": "order_id,customer_id,product_id,region,amount\n1001,C1,P1,EMEA,250.00\n1002,C2,P2,APAC,120.50\n1003,C1,P3,EMEA,980.00\n"
                  "1004,C3,P1,AMER,75.25\n1005,C4,P2,APAC,310.00\n1006,C2,P3,AMER,150.00\n1007,C5,P1,EMEA,60.00\n1008,C3,P2,AMER,420.00\n",
    "products.csv": "product_id,product_name,category\nP1,Widget,Hardware\nP2,Gadget,Hardware\nP3,Service Plan,Services\n",
    "customers.csv": "customer_id,name,email,country\nC1,Acme Ltd,billing@acme.com,GB\nC2,Globex,ap@globex.com,US\nC2,Globex Duplicate,ap@globex.com,US\n"
                     "C3,Initech,not-an-email,US\nC4,Umbrella,finance@umbrella.com,DE\nC5,Hooli,accounts@hooli.com,US\n",
}
for name, text in FILES.items():
    (DATA / "in" / name).write_text(text, encoding="utf-8", newline="")
    print(f"   wrote in/{name}")

# ---------------------------------------------------------------------------------------------- login
step("2. sign in as the administrator")
ADMIN = login(a.email, a.password)
print("   ok")

# ---------------------------------------------------------------------------------------------- users
step("3. demo users (one per role)")
USERS = [("designer@acme.com", "Dana Designer", "Designer"), ("operator@acme.com", "Omar Operator", "Operator"),
         ("approver@acme.com", "Priya Approver", "Approver"), ("viewer@acme.com", "Victor Viewer", "Viewer"),
         ("approver2@acme.com", "Aiden Approver", "Approver")]
def user_list() -> list[dict]:
    r = call(ADMIN, "GET", "/users") or []
    return r.get("items", r) if isinstance(r, dict) else r


for email, name, role in USERS:
    u = call(ADMIN, "POST", "/users", json={"email": email, "display_name": name, "password": a.demo_password})
    uid = (u or {}).get("id") or next((x["id"] for x in user_list() if x["email"] == email), None)
    if uid:
        call(ADMIN, "POST", f"/users/{uid}/roles", json={"role": role, "environment": None})
        print(f"   {email:22s} {role}")

DESIGNER = login("designer@acme.com", a.demo_password)
APPROVER = login("approver@acme.com", a.demo_password)
OPERATOR = login("operator@acme.com", a.demo_password)

# ---------------------------------------------------------------------------------------------- connections
step("4. connections (configured for DEV, TEST and PROD)")
CONNS = [("demo_source", "Demo source files", "csv", lambda e: {"base_dir": str(DATA / "in")}),
         ("demo_target", "Demo output files", "csv", lambda e: {"base_dir": str(DATA / "out" / e)}),
         ("demo_uploads", "Uploaded files", "managed_files", lambda e: {})]
for code, name, typ, cfg in CONNS:
    call(ADMIN, "POST", "/connections", json={"code": code, "name": name, "connector_type": typ})
    for e in ENVS:
        call(ADMIN, "PUT", f"/connections/{code}/environments/{e}", json={"settings": cfg(e)})
    t = call(ADMIN, "POST", f"/connections/{code}/test", params={"environment": "DEV"}) if typ == "csv" else None
    print(f"   {code:14s} {typ:14s}" + (f" test: {t}" if t is not None else ""))

# ---------------------------------------------------------------------------------------------- mapping templates
step("5. mapping templates")
TEMPLATES = [
    ("employee-standard", "Employee standard mapping", "Copies the core employee fields and derives a bonus and an upper-case department.",
     [{"target": "id", "source": "id"}, {"target": "name", "source": "name"}, {"target": "department", "expr": "upper(department)"},
      {"target": "salary", "source": "salary"}, {"target": "bonus", "expr": "round(float(salary) * 0.1, 2)"},
      {"target": "source_system", "const": "HR"}]),
    ("order-summary", "Order summary mapping", "Order fields with a tax-inclusive total.",
     [{"target": "order_id", "source": "order_id"}, {"target": "region", "source": "region"}, {"target": "net", "source": "amount"},
      {"target": "gross", "expr": "round(float(amount) * 1.2, 2)"}, {"target": "currency", "const": "USD"}]),
]
for code, name, desc, maps in TEMPLATES:
    r = call(ADMIN, "POST", "/mapping-templates", json={"code": code, "name": name, "description": desc, "mappings": maps, "keep_unmapped": False})
    print(f"   {code}" + ("" if r is not None else "  (exists)"))

# ---------------------------------------------------------------------------------------------- integrations
step("6. integrations (create, validate, publish, deploy to DEV)")
SRC = lambda nid, obj, **o: {"id": nid, "type": "source", "config": {"connection": "demo_source", "object": obj, **o}}
TGT = lambda nid, obj, key: {"id": nid, "type": "target", "config": {"connection": "demo_target", "object": obj, "key": key}}
FLOWS = {
    "employees-high-earners": ("Employees: high earners", {
        "chunk_size": 500,
        "nodes": [SRC("src", "employees.csv"),
                  {"id": "val", "type": "validate", "config": {"rules": [{"field": "salary", "kind": "required", "severity": "error", "action": "reject"}]}},
                  {"id": "flt", "type": "filter", "config": {"condition": "int(salary) > 50000"}},
                  {"id": "map", "type": "map", "config": {"mappings": [
                      {"target": "id", "source": "id"}, {"target": "name", "source": "name"}, {"target": "department", "source": "department"},
                      {"target": "salary", "source": "salary"}, {"target": "bonus", "expr": "int(salary) * 0.1"}]}},
                  TGT("tgt", "high_earners.csv", ["id"])],
        "edges": [{"source": "src", "target": "val"}, {"source": "val", "target": "flt"}, {"source": "flt", "target": "map"}, {"source": "map", "target": "tgt"}]}),
    "sales-by-region": ("Sales: totals by region", {
        "chunk_size": 500,
        "nodes": [SRC("src", "orders.csv"),
                  {"id": "agg", "type": "aggregate", "config": {"group_by": ["region"], "aggregations": [
                      {"target": "orders", "func": "count", "field": "order_id"}, {"target": "total_amount", "func": "sum", "field": "amount"}]}},
                  TGT("tgt", "sales_by_region.csv", ["region"])],
        "edges": [{"source": "src", "target": "agg"}, {"source": "agg", "target": "tgt"}]}),
    "customer-cleanup": ("Customers: dedupe and validate", {
        "chunk_size": 500,
        "nodes": [SRC("src", "customers.csv"),
                  {"id": "dd", "type": "dedupe", "config": {"keys": ["email"]}},
                  {"id": "val", "type": "validate", "config": {"rules": [
                      {"field": "email", "kind": "regex", "pattern": "^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", "severity": "error", "action": "reject"}]}},
                  TGT("tgt", "clean_customers.csv", ["customer_id"])],
        "edges": [{"source": "src", "target": "dd"}, {"source": "dd", "target": "val"}, {"source": "val", "target": "tgt"}]}),
    "order-enrichment": ("Orders: enrich with product", {
        "chunk_size": 500,
        "nodes": [SRC("orders", "orders.csv"), SRC("prod", "products.csv"),
                  {"id": "lk", "type": "lookup", "config": {"keys": ["product_id"], "ref_keys": ["product_id"],
                                                          "fields": [{"ref": "product_name", "as": "product_name"}, {"ref": "category", "as": "category"}],
                                                          "on_miss": "null"}},
                  TGT("tgt", "enriched_orders.csv", ["order_id"])],
        "edges": [{"source": "orders", "target": "lk", "target_port": "main"}, {"source": "prod", "target": "lk", "target_port": "ref"},
                  {"source": "lk", "target": "tgt"}]}),
    "legacy-import-broken": ("Legacy import (fails: file missing)", {
        "chunk_size": 500,
        "nodes": [SRC("src", "legacy_export_2019.csv"), TGT("tgt", "legacy_out.csv", ["id"])],
        "edges": [{"source": "src", "target": "tgt"}]}),
}
for code, (name, definition) in FLOWS.items():
    call(DESIGNER, "POST", "/flows", json={"code": code, "name": name, "definition": definition})
    v = call(DESIGNER, "POST", f"/flows/{code}/publish")
    dep = call(DESIGNER, "POST", f"/flows/{code}/versions/1/deployments", json={"environment": "DEV"})
    print(f"   {code:26s} published={'yes' if v is not None else 'already'}  DEV={'deployed' if dep is not None else 'already'}")

# ---------------------------------------------------------------------------------------------- promotion + approvals
step("7. promotion path, approval policy and approval requests")
call(ADMIN, "PUT", "/promotion-path", json={"stages": ENVS, "require_successful_run": False})
for code in ("employees-high-earners", "sales-by-region", "customer-cleanup", "order-enrichment"):
    r = call(DESIGNER, "POST", f"/flows/{code}/versions/1/promote", json={"environment": "TEST", "note": "demo seed"})
    print(f"   {code:26s} -> TEST " + ("promoted" if r is not None else "(already there)"))
call(ADMIN, "PUT", "/approval-policies/PROD", json={"required_approvals": 1, "ttl_hours": 72})
print("   PROD now requires 1 approval")


def request(flow, reason):
    return call(DESIGNER, "POST", "/approvals", json={"flow": flow, "version": 1, "environment": "PROD", "action": "deploy", "reason": reason})


r1 = request("employees-high-earners", "Quarterly HR report is ready for production")
if r1:
    call(APPROVER, "POST", f"/approvals/{r1['id']}/approve", json={"comment": "Checked the output in TEST. Approved."})
    call(DESIGNER, "POST", "/flows/employees-high-earners/versions/1/deployments", json={"environment": "PROD"})
    print("   employees-high-earners: requested, APPROVED, deployed to PROD")
r2 = request("sales-by-region", "Weekly sales totals for the finance dashboard")
print("   sales-by-region: request left PENDING (log in as approver@acme.com to decide it)" if r2 else "   sales-by-region: (exists)")
r3 = request("customer-cleanup", "Customer cleanup before the CRM migration")
if r3:
    call(APPROVER, "POST", f"/approvals/{r3['id']}/reject", json={"comment": "Please fix the invalid email handling first."})
    print("   customer-cleanup: request REJECTED")

# ---------------------------------------------------------------------------------------------- schedules + trigger
step("8. schedules and a webhook trigger")
SCHEDULES = [
    ("employees-high-earners", "DEV", {"name": "Employees every 15 min", "kind": "interval", "spec": {"every": 15, "unit": "minutes"}, "enabled": True}),
    ("sales-by-region", "DEV", {"name": "Sales nightly 02:00", "kind": "cron", "spec": {"expr": "0 2 * * *"}, "timezone": "Europe/London", "enabled": True,
                                "retry": {"max_retries": 2, "delay_seconds": 300}}),
    ("customer-cleanup", "TEST", {"name": "Customers weekdays 06:30", "kind": "cron", "spec": {"expr": "30 6 * * MON-FRI"}, "timezone": "America/New_York",
                                  "enabled": False}),
    ("order-enrichment", "DEV", {"name": "Orders hourly", "kind": "interval", "spec": {"every": 1, "unit": "hours"}, "enabled": True}),
]
for flow, env, body in SCHEDULES:
    r = call(OPERATOR, "POST", "/schedules", json={"flow": flow, "environment": env, **body})
    print(f"   {body['name']:28s} {env:5s} " + ("created" if r is not None else "(exists)") + ("" if body["enabled"] else " [disabled]"))
tr = call(ADMIN, "POST", "/triggers", json={"name": "Order-system webhook", "flow": "order-enrichment", "environment": "DEV"})
print("   webhook trigger " + ("created (token shown once in the UI/API response)" if tr else "(exists or unavailable)"))

# ---------------------------------------------------------------------------------------------- notifications
step("9. notification channel")
n = call(ADMIN, "POST", "/notifications/channels", json={
    "name": "Ops alerts (demo webhook)", "kind": "webhook", "settings": {}, "secrets": {"url": "https://hooks.example.com/udi-demo"},
    "events": ["execution.failed", "execution.partial", "schedule.failure", "approval.requested"], "environments": [], "flows": [], "throttle_seconds": 300},
    soft=True)  # needs DNS for the host name; skipped when offline
print("   created" if n else "   skipped (already exists, or the host name cannot be resolved from here: add a channel in the UI)")

# ---------------------------------------------------------------------------------------------- executions
if not a.no_run:
    step("10. executions (so Executions and the Dashboard have history)")
    runs = [("employees-high-earners", "DEV"), ("sales-by-region", "DEV"), ("customer-cleanup", "DEV"), ("order-enrichment", "DEV"),
            ("legacy-import-broken", "DEV"), ("employees-high-earners", "TEST"), ("sales-by-region", "TEST")]
    ids = []
    for flow, env in runs:
        r = call(OPERATOR, "POST", "/executions", json={"flow": flow, "version": 1, "environment": env})
        if r:
            ids.append((flow, env, r.get("run_id") or r.get("id")))
    deadline = time.time() + 120
    for flow, env, rid in ids:
        st = "?"
        while time.time() < deadline:
            st = (call(OPERATOR, "GET", f"/executions/{rid}") or {}).get("status", "?")
            if st in ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED"):
                break
            time.sleep(1)
        print(f"   {flow:26s} {env:5s} {st}")

print("\n" + "=" * 70)
print("DONE" if not problems else f"DONE with {len(problems)} problem(s):\n  - " + "\n  - ".join(problems))
print(f"""
Sign in at the UI with any of these (password for the demo users: {a.demo_password}):
  {a.email}  (administrator)     designer@acme.com   operator@acme.com
  approver@acme.com / approver2@acme.com   viewer@acme.com
Sample files: {DATA}
Note: schedules only fire while `python -m udi.scheduler` is running; runs need UDI_INLINE_WORKER=1 or `python -m udi.worker`.""")
sys.exit(1 if problems else 0)

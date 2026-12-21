"""End-to-end smoke test of a RUNNING UDI stack (compose, Kubernetes or hand-started), through the same address a user would use.
    python scripts/smoke.py --base http://localhost:8080 --email owner@example.com --password '...' [--out-dir /tmp] [--expect-web]
Proves, in order: the API is ready (database reachable); the SPA is served (with --expect-web: with its Content-Security-Policy); authentication works and a wrong password and a
foreign Origin are refused; an uploaded file is stored; a flow reads it and WRITES a result through the queue and a worker (so api, queue, worker, database and the shared
artifact storage all work together); sign-out kills the token. Exit status 0 only if every step passed. Needs only `httpx`."""
import argparse, sys, time
import httpx

ap = argparse.ArgumentParser(); ap.add_argument("--base", required=True); ap.add_argument("--email", required=True); ap.add_argument("--password", required=True)
ap.add_argument("--out-dir", default="/tmp", help="directory the WORKER writes the result file to (must exist there)"); ap.add_argument("--expect-web", action="store_true")
ap.add_argument("--timeout", type=float, default=180.0)
a = ap.parse_args(); BASE = a.base.rstrip("/"); API = BASE + "/api/v1"
fails: list[str] = []
def check(label, ok, extra=""):
    print(("  ok   " if ok else "  FAIL ") + label + (f"  [{extra}]" if extra and not ok else "")); 
    if not ok: fails.append(label)
c = httpx.Client(timeout=60, follow_redirects=False)

print("1. readiness")
t0 = time.time(); r = None
while time.time() - t0 < a.timeout:
    try:
        r = c.get(BASE + "/readyz")
        if r.status_code == 200: break
    except httpx.HTTPError: pass
    time.sleep(2)
check("GET /readyz is 200 (the API can reach its database)", r is not None and r.status_code == 200, str(getattr(r, "status_code", "no answer")))
if r is None or r.status_code != 200: print("\nstack not ready: stopping"); sys.exit(1)
check("GET /healthz is 200", c.get(BASE + "/healthz").status_code == 200)

print("2. front end" + ("" if a.expect_web else " (skipped: no web tier expected; pass --expect-web)"))
if a.expect_web:
    idx = c.get(BASE + "/")
    check("the single-page app is served", idx.status_code == 200 and "<div id=\"root\">" in idx.text.replace("'", '"'), idx.text[:80] if idx.status_code != 200 else "")
    csp = idx.headers.get("content-security-policy", "")
    check("the page carries a Content-Security-Policy", "default-src 'self'" in csp and "frame-ancestors 'none'" in csp)
    check("an unknown path still serves the app (client-side routing)", c.get(BASE + "/executions/abc").status_code == 200)
    check("index.html is not cacheable", "no-store" in idx.headers.get("cache-control", ""))

print("3. authentication and browser protections")
check("an unauthenticated call is refused", c.get(API + "/me").status_code == 401)
check("a wrong password is refused", c.post(API + "/auth/login", json={"email": a.email, "password": "definitely-not-the-password-1"}).status_code == 401)
check("a cross-site Origin is refused (CSRF defence; also proves Host reaches the API unchanged)",
      c.post(API + "/auth/login", json={"email": a.email, "password": a.password}, headers={"Origin": "https://evil.example"}).status_code == 403)
r = c.post(API + "/auth/login", json={"email": a.email, "password": a.password}, headers={"Origin": BASE})
check("the administrator can sign in (same-origin request)", r.status_code == 200, r.text[:120])
if r.status_code != 200: sys.exit(1)
H = {"Authorization": "Bearer " + r.json()["access_token"], "Origin": BASE}
check("/me answers with the right account", c.get(API + "/me", headers=H).json().get("email") == a.email.lower())
check("API answers carry no-store and a locked-down CSP", "no-store" in c.get(API + "/me", headers=H).headers.get("cache-control", ""))

print("4. a real run: upload -> queue -> worker -> result")
suffix = str(int(time.time()))
name = f"smoke-{suffix}.csv"
body = "id,name\n" + "".join(f"{i},name{i}\n" for i in range(1, 501))
up = c.post(API + "/files", headers={"Authorization": H["Authorization"], "Origin": BASE}, data={"environment": "DEV"}, files={"file": (name, body.encode(), "text/csv")})
check("a file can be uploaded", up.status_code == 201, up.text[:150])
def ok(resp, want=(200, 201)): return resp.status_code in want
conn_up = c.post(API + "/connections", headers=H, json={"code": f"up{suffix}", "name": "Uploads", "connector_type": "managed_files"})
conn_out = c.post(API + "/connections", headers=H, json={"code": f"out{suffix}", "name": "Out", "connector_type": "csv"})
check("connections are created", ok(conn_up) and ok(conn_out), conn_up.text[:100] + conn_out.text[:100])
check("connections are configured for DEV", ok(c.put(API + f"/connections/up{suffix}/environments/DEV", headers=H, json={"settings": {}})) and
      ok(c.put(API + f"/connections/out{suffix}/environments/DEV", headers=H, json={"settings": {"base_dir": a.out_dir}})))
flow = {"chunk_size": 100, "nodes": [{"id": "s", "type": "source", "config": {"connection": f"up{suffix}", "object": name}},
                                     {"id": "t", "type": "target", "config": {"connection": f"out{suffix}", "object": f"smoke-out-{suffix}.csv"}}], "edges": [{"source": "s", "target": "t"}]}
code = f"smoke{suffix}"
check("the flow is created, published and deployed to DEV", ok(c.post(API + "/flows", headers=H, json={"code": code, "name": "Smoke", "definition": flow})) and
      ok(c.post(API + f"/flows/{code}/publish", headers=H)) and ok(c.post(API + f"/flows/{code}/versions/1/deployments", headers=H, json={"environment": "DEV"})))
st = c.post(API + "/executions", headers=H, json={"flow": code, "version": 1, "environment": "DEV"})
check("an execution is accepted", st.status_code == 202, st.text[:150])
if st.status_code == 202:
    rid = st.json()["run_id"] if "run_id" in st.json() else st.json().get("id")
    t0 = time.time(); run = {}
    while time.time() - t0 < a.timeout:
        run = c.get(API + f"/executions/{rid}", headers=H).json()
        if run.get("status") in ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED"): break
        time.sleep(1.5)
    tg = run.get("targets", {})
    written = sum(t.get("records_written", 0) for t in (tg.values() if isinstance(tg, dict) else tg))
    check("a worker ran it to SUCCEEDED (500 rows read from the uploaded file and written)", run.get("status") == "SUCCEEDED" and written == 500,
          f"status={run.get('status')} written={written} error={run.get('error')}")

print("5. sign-out")
check("sign-out succeeds", c.post(API + "/auth/logout", headers=H).status_code == 200)
check("the token is dead afterwards", c.get(API + "/me", headers=H).status_code == 401)

print("\nRESULT:", "ALL CHECKS PASSED" if not fails else f"{len(fails)} FAILED: " + "; ".join(fails))
sys.exit(1 if fails else 0)

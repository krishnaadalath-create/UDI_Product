"""Serves frontend/dist like deploy/default.conf.template does (same CSP/headers from security-headers.conf, SPA fallback, /api proxied with Host preserved) and drives real Chrome."""
import json, os, re, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import httpx
SP = Path(sys.argv[1]); BACKEND = Path(sys.argv[2]); ROOT = BACKEND.parent; DIST = Path(sys.argv[3]) / "dist"  # same arguments as every orchestrator: <scratch> <backend> <frontend>
sys.path.insert(0, str(BACKEND))
import cryptography.fernet as F
work = SP / "csp"; work.mkdir(exist_ok=True)
for f in work.glob("c.db*"): f.unlink()
conf = (ROOT / "frontend" / "deploy" / "security-headers.conf").read_text()
HEADERS = {m.group(1): m.group(2) for m in re.finditer(r'add_header (\S+) "([^"]*)" always;', conf)}
print("headers served:", sorted(HEADERS))
PW = "mp-zebra-orbit-pass-1"
env = {**os.environ, "UDI_DATABASE_URL": f"sqlite:///{(work / 'c.db').as_posix()}", "UDI_JWT_SECRET": "csp-secret-" * 5, "UDI_SECRETS_KEY": F.Fernet.generate_key().decode(), "UDI_ADMIN_PASSWORD": PW,
       "UDI_LICENCE_ENFORCEMENT": "off", "UDI_TRUST_PROXY": "1", "UDI_ARTIFACT_DIR": str(work / "art")}
def sh(*a): subprocess.run([sys.executable, "-m", *a], cwd=BACKEND, env=env, check=True, capture_output=True)
sh("alembic", "upgrade", "head"); sh("udi.platform.bootstrap", "acme", "Acme", "admin@acme.com")
api = subprocess.Popen([sys.executable, "-m", "uvicorn", "udi.api.main:app", "--port", "8052", "--log-level", "warning"], cwd=BACKEND, env=env, stdout=open(work / "api.log", "w"), stderr=subprocess.STDOUT)
TYPES = {".js": "application/javascript", ".css": "text/css", ".html": "text/html", ".svg": "image/svg+xml", ".json": "application/json", ".map": "application/json"}
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def _send(self, code, body, ctype, extra):
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        for k, v in extra.items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)
    def _do(self):
        if self.path.startswith("/api/") or self.path in ("/healthz", "/readyz"):
            n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n) if n else None
            h = {k: v for k, v in self.headers.items() if k.lower() not in ("connection", "content-length", "transfer-encoding")}
            r = httpx.request(self.command, "http://127.0.0.1:8052" + self.path, headers=h, content=body, timeout=60)  # Host stays the browser's
            self.send_response(r.status_code)
            for k, v in r.headers.items():
                if k.lower() not in ("content-length", "transfer-encoding", "connection", "content-encoding"): self.send_header(k, v)
            self.send_header("Content-Length", str(len(r.content))); self.end_headers(); self.wfile.write(r.content); return
        p = DIST / self.path.split("?")[0].lstrip("/")
        if self.path.startswith("/assets/") and p.is_file():
            self._send(200, p.read_bytes(), TYPES.get(p.suffix, "application/octet-stream"), {**HEADERS, "Cache-Control": "public, max-age=31536000, immutable"})
        else:  # try_files $uri /index.html
            f = p if p.is_file() else DIST / "index.html"
            self._send(200, f.read_bytes(), TYPES.get(f.suffix, "text/html"), {**HEADERS, "Cache-Control": "no-store"})
    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _do
srv = ThreadingHTTPServer(("127.0.0.1", 8053), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
try:
    for _ in range(60):
        try:
            if httpx.get("http://127.0.0.1:8052/readyz").status_code == 200: break
        except Exception: time.sleep(0.5)
    r = subprocess.run(["node", str(SP / "csp_ui.mjs"), str(SP), json.dumps({"pw": PW, "csp": HEADERS["Content-Security-Policy"]})], cwd=SP, capture_output=True, text=True, timeout=240)
    print(r.stdout, r.stderr[-1500:])
finally:
    srv.shutdown(); subprocess.run(["taskkill", "/F", "/T", "/PID", str(api.pid)], capture_output=True)

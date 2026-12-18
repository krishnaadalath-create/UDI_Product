"""Real local servers for delivery tests: scriptable HTTP receiver + minimal SMTP server."""
import base64
import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


class Receiver:
    def __init__(self):
        self.requests: list[dict] = []
        self.status = 200  # int, or list of ints consumed one per request (last repeats)
        self.location = None
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(n)
                outer.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                st = outer.status
                if isinstance(st, list):
                    st = st.pop(0) if len(st) > 1 else st[0]
                self.send_response(st)
                if outer.location:
                    self.send_header("Location", outer.location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):  # test control channel: /__set/<code>, /__count, /__last
                body = b"ok"
                if self.path.startswith("/__set/"):
                    outer.status = int(self.path.rsplit("/", 1)[1])
                elif self.path == "/__count":
                    body = str(len(outer.requests)).encode()
                elif self.path == "/__last" and outer.requests:
                    r = outer.requests[-1]
                    body = json.dumps({"headers": r["headers"], "body": r["body"].decode()}).encode()
                elif self.path == "/__all":
                    body = json.dumps([json.loads(r["body"]) for r in outer.requests]).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/hook"

    def json(self, i=-1):
        return json.loads(self.requests[i]["body"])

    def close(self):
        self.srv.shutdown(); self.srv.server_close()


class Smtp:
    """Speaks just enough SMTP. Records messages, AUTH credentials, and can refuse recipients / greet with 421."""

    def __init__(self, greeting="220 fake ESMTP", refuse=("bad@acme.test",), require_auth=False):
        self.messages: list[dict] = []
        self.auth: list[tuple[str, str]] = []
        outer = self

        class H(socketserver.StreamRequestHandler):
            def reply(self, s):
                self.wfile.write((s + "\r\n").encode()); self.wfile.flush()

            def handle(self):
                self.reply(greeting)
                if greeting.startswith("4"):
                    return
                rcpts, sender, authed = [], "", not require_auth
                while True:
                    line = self.rfile.readline().decode(errors="replace").rstrip("\r\n")
                    if not line:
                        return
                    cmd = line.upper()
                    if cmd.startswith("EHLO") or cmd.startswith("HELO"):
                        self.wfile.write(b"250-fake\r\n250 AUTH PLAIN LOGIN\r\n"); self.wfile.flush()
                    elif cmd.startswith("AUTH PLAIN"):
                        user, pw = base64.b64decode(line.split()[2]).decode().split("\0")[1:]
                        outer.auth.append((user, pw)); authed = True; self.reply("235 ok")
                    elif cmd.startswith("MAIL FROM"):
                        sender = line.split(":", 1)[1].strip(); self.reply("250 ok" if authed else "530 auth required")
                    elif cmd.startswith("RCPT TO"):
                        a = line.split(":", 1)[1].strip().strip("<>")
                        if a in refuse:
                            self.reply("550 no such user")
                        else:
                            rcpts.append(a); self.reply("250 ok")
                    elif cmd == "DATA":
                        self.reply("354 go")
                        data = []
                        while True:
                            l = self.rfile.readline().decode(errors="replace")
                            if l in (".\r\n", ".\n", ""):
                                break
                            data.append(l)
                        outer.messages.append({"from": sender, "to": rcpts, "data": "".join(data)})
                        self.reply("250 queued")
                    elif cmd == "QUIT":
                        self.reply("221 bye"); return
                    else:
                        self.reply("250 ok")

        class S(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.srv = S(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown(); self.srv.server_close()

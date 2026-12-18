"""Programmable local HTTP/HTTPS API server + throwaway CA for connector tests."""
import datetime as dt
import json
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class Req:
    def __init__(self, method, raw_path, headers, body):
        u = urlsplit(raw_path)
        self.method, self.raw_path, self.path = method, raw_path, u.path
        self.query = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.headers, self.body = headers, body

    def json(self):
        return json.loads(self.body)


class FakeApi:
    """handler(req) -> (status, headers, body). body: dict/list -> JSON, str -> text, bytes -> raw."""

    def __init__(self, handler=None, tls: tuple[str, str] | None = None, delay: float = 0.0):
        self.requests: list[Req] = []
        self.handler = handler or (lambda r: (200, {}, {}))
        self.delay = delay
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = Req(self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, self.rfile.read(n) if n else b"")
                outer.requests.append(req)
                if outer.delay:
                    time.sleep(outer.delay)
                status, hdrs, body = outer.handler(req)
                if isinstance(body, (dict, list)):
                    data, ct = json.dumps(body).encode(), "application/json"
                elif isinstance(body, str):
                    data, ct = body.encode(), "text/plain"
                else:
                    data, ct = body or b"", "application/octet-stream"
                self.send_response(status)
                self.send_header("Content-Type", hdrs.pop("Content-Type", ct))
                self.send_header("Content-Length", str(len(data)))
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _do

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(*tls)
            self.srv.socket = ctx.wrap_socket(self.srv.socket, server_side=True)
        self.port = self.srv.server_address[1]
        self.scheme = "https" if tls else "http"
        self.base = f"{self.scheme}://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def hostbase(self, host: str) -> str:
        return f"{self.scheme}://{host}:{self.port}"

    def close(self):
        self.srv.shutdown(); self.srv.server_close()


def make_ca_and_leaf(tmp_path, names=("api.test",)):
    """Returns (ca_pem_path, cert_path, key_path) for a leaf valid for `names`, signed by a throwaway CA."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    def key():
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc)
    ca_key, leaf_key = key(), key()
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "UDI test CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=2))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False, key_encipherment=False,
                                       data_encipherment=False, key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False).sign(ca_key, hashes.SHA256()))
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])).issuer_name(ca_name)
            .public_key(leaf_key.public_key()).serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False).sign(ca_key, hashes.SHA256()))
    d = tmp_path
    ca_p, c_p, k_p = d / "ca.pem", d / f"leaf-{names[0]}.pem", d / f"leaf-{names[0]}.key"
    ca_p.write_bytes(ca.public_bytes(serialization.Encoding.PEM)); c_p.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    k_p.write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    return str(ca_p), str(c_p), str(k_p)

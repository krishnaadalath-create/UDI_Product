"""A deliberately configurable OpenID Connect provider used ONLY by tests. It is written by us, so passing against it proves we implement the protocol the way
we read it, and that we refuse each tampering mode below; it is not a substitute for a test against a real identity provider (stated in docs/SECURITY.md)."""
import base64
import hashlib
import secrets
import threading
import time
from urllib.parse import urlencode

import jwt
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from jwt.algorithms import RSAAlgorithm


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


class MockIdp:
    def __init__(self, port: int, client_id="udi-client", client_secret="s3cret-value"):
        self.port, self.client_id, self.client_secret = port, client_id, client_secret
        self.issuer = f"http://127.0.0.1:{port}"
        self.key = rsa.generate_private_key(65537, 2048)
        self.other_key = rsa.generate_private_key(65537, 2048)
        self.kid = "k1"
        self.mode = "ok"
        self.claims = {"sub": "idp-user-1", "email": "dana@acme.com", "email_verified": True, "name": "Dana"}
        self.codes: dict[str, dict] = {}
        self.token_calls: list[dict] = []
        self.discovery_issuer = self.issuer
        self.app = self._make()
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("mock idp did not start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(5)

    def jwks(self):
        j = RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True) if hasattr(RSAAlgorithm.to_jwk, "__call__") else {}
        return {"keys": [{**j, "kid": self.kid, "use": "sig", "alg": "RS256"}]}

    def _id_token(self, code_row: dict) -> str:
        now = int(time.time())
        c = {"iss": self.issuer, "aud": self.client_id, "iat": now, "exp": now + 300, "nonce": code_row["nonce"], **self.claims}
        m = self.mode
        if m == "bad_nonce":
            c["nonce"] = "something-else"
        elif m == "bad_aud":
            c["aud"] = "another-client"
        elif m == "bad_iss":
            c["iss"] = "http://evil.example"
        elif m == "expired":
            c["iat"], c["exp"] = now - 7200, now - 3600
        elif m == "multi_aud_no_azp":
            c["aud"] = [self.client_id, "other"]
        elif m == "no_sub":
            c.pop("sub")
        pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        if m == "alg_none":
            return jwt.encode(c, None, algorithm="none", headers={"kid": self.kid})
        if m == "hs256_with_pubkey":  # the classic algorithm-confusion attack: HMAC signed with the public key as the secret
            pub = self.key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
            h = _b64(b'{"alg":"HS256","typ":"JWT","kid":"k1"}')
            body = _b64(__import__("json").dumps(c).encode())
            import hmac
            return f"{h}.{body}." + _b64(hmac.new(pub, f"{h}.{body}".encode(), hashlib.sha256).digest())
        if m == "wrong_key":
            pem = self.other_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        return jwt.encode(c, pem, algorithm="RS256", headers={"kid": self.kid})

    def _make(self) -> FastAPI:
        app, me = FastAPI(), self

        @app.get("/.well-known/openid-configuration")
        def disco():
            return {"issuer": me.discovery_issuer, "authorization_endpoint": f"{me.issuer}/authorize", "token_endpoint": f"{me.issuer}/token", "jwks_uri": f"{me.issuer}/jwks",
                    "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"], "code_challenge_methods_supported": ["S256"]}

        @app.get("/jwks")
        def jwks():
            return me.jwks()

        @app.get("/authorize")
        def authorize(request: Request, client_id: str, redirect_uri: str, state: str, nonce: str, code_challenge: str, code_challenge_method: str, response_type: str, scope: str = ""):
            if client_id != me.client_id or code_challenge_method != "S256" or response_type != "code" or "openid" not in scope.split():
                return JSONResponse({"error": "invalid_request"}, status_code=400)
            code = secrets.token_urlsafe(16)
            me.codes[code] = {"nonce": nonce, "challenge": code_challenge, "redirect_uri": redirect_uri, "used": False}
            return RedirectResponse(redirect_uri + "?" + urlencode({"code": code, "state": state}), status_code=302)

        @app.post("/token")
        def token(request: Request, grant_type: str = Form(), code: str = Form(), redirect_uri: str = Form(), code_verifier: str = Form(default=""), client_id: str = Form(default=""),
                  client_secret: str = Form(default="")):
            auth = request.headers.get("authorization", "")
            if auth.startswith("Basic "):
                cid, _, sec = base64.b64decode(auth[6:]).decode().partition(":")
            else:
                cid, sec = client_id, client_secret
            me.token_calls.append({"cid": cid, "has_secret": bool(sec), "basic": auth.startswith("Basic ")})
            row = me.codes.get(code)
            if grant_type != "authorization_code" or not row or row["used"] or cid != me.client_id or sec != me.client_secret or row["redirect_uri"] != redirect_uri:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            if _b64(hashlib.sha256(code_verifier.encode()).digest()) != row["challenge"]:  # PKCE
                return JSONResponse({"error": "invalid_grant", "error_description": "pkce"}, status_code=400)
            row["used"] = True
            return {"access_token": "at", "token_type": "Bearer", "id_token": me._id_token(row)}

        return app

"""Password hashing (scrypt), JWT, secrets providers, masking."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import time
from typing import Protocol

import jwt

_SECRET_KEY_RE = re.compile(r"(pass(word)?|secret|token|private.?key|api.?key|credential)", re.I)


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, s, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=base64.b64decode(s), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:  # noqa: BLE001 - malformed hash => fail closed
        return False


def make_token(secret: str, user_id: str, ttl_s: int, jti: str | None = None) -> str:
    now = int(time.time())
    claims = {"sub": user_id, "iat": now, "exp": now + ttl_s}
    if jti:
        claims["jti"] = jti  # the session this token belongs to: revoking the session kills the token
    return jwt.encode(claims, secret, algorithm="HS256")


def read_claims(secret: str, token: str) -> dict | None:
    try:
        return jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.PyJWTError:
        return None


def read_token(secret: str, token: str) -> str | None:
    try:
        return jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["exp", "sub"]})["sub"]
    except jwt.PyJWTError:
        return None


# Setting names that contain secret-like words but are configuration, not credentials. Everything else that LOOKS secret
# (password, token, api_key, client_secret, private_key, passphrase, ...) must go through the write-only secrets field.
NON_SECRET_SETTINGS = {"token_url", "api_key_in", "api_key_name", "wss_password_type", "auth_type", "client_id", "host_key_sha256", "host_key",
                       "max_tokens"}


def looks_secret(key: str) -> bool:
    k = key.strip()
    return k.lower() not in NON_SECRET_SETTINGS and bool(_SECRET_KEY_RE.search(k))


def mask_payload(payload):
    """Mask record values: keep first char + length hint. Used when the viewer lacks payload permission."""
    if isinstance(payload, dict):
        return {k: mask_payload(v) for k, v in payload.items()}
    if payload is None:
        return None
    s = str(payload)
    return s[:1] + "*" * min(len(s) - 1, 6) if s else s


class SecretsProvider(Protocol):
    def put(self, ref: str, values: dict[str, str]) -> None: ...
    def get(self, ref: str) -> dict[str, str]: ...


class InMemorySecrets:
    """Dev/test only. Production adapters (Vault / cloud KMS) implement the same protocol."""

    def __init__(self) -> None:
        self._d: dict[str, dict[str, str]] = {}

    def put(self, ref, values):
        self._d[ref] = dict(values)

    def get(self, ref):
        return dict(self._d.get(ref, {}))

    def delete(self, ref):
        self._d.pop(ref, None)

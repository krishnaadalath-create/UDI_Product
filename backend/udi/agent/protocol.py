"""Agent <-> control plane protocol: Ed25519 request signing, signed instructions, typed record encoding.

Request authentication (agent -> control plane)
    headers: X-UDI-Agent, X-UDI-Timestamp (unix s), X-UDI-Nonce (random), X-UDI-Signature (base64 Ed25519)
    signed string: "UDI-AGENT-V1\\n" METHOD "\\n" PATH "\\n" agent_id "\\n" timestamp "\\n" nonce "\\n" sha256(body)
  The server accepts a (agent, nonce) once and only inside a +-SKEW window, so a captured request cannot be replayed.
Instruction authentication (control plane -> agent)
    every RPC the agent receives carries a signature over its canonical JSON made with the control plane's signing key
    (public key pinned at enrolment) and is bound to ONE agent id and an expiry, so neither a TLS-terminating proxy nor a
    tampered database row can make an agent run something the control plane did not issue."""
from __future__ import annotations

import base64
import datetime as dt
import decimal
import hashlib
import json
import os
import time
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

SKEW_SECONDS = 120
NONCE_TTL_SECONDS = 300
PREFIX = "UDI-AGENT-V1"


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s.encode(), validate=True)


# ------------------------------------------------------------------------------------------------ keys
def generate_keypair() -> tuple[str, str]:
    """-> (private_b64, public_b64), raw 32-byte Ed25519 keys."""
    k = Ed25519PrivateKey.generate()
    priv = k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    pub = k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return b64(priv), b64(pub)


def public_from_private(priv_b64: str) -> str:
    k = Ed25519PrivateKey.from_private_bytes(unb64(priv_b64))
    return b64(k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def sign(priv_b64: str, message: bytes) -> str:
    return b64(Ed25519PrivateKey.from_private_bytes(unb64(priv_b64)).sign(message))


def verify(pub_b64: str, signature_b64: str, message: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(unb64(pub_b64)).verify(unb64(signature_b64), message)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def fingerprint(pub_b64: str) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(unb64(pub_b64)).digest()).decode().rstrip("=")


def write_private_key(path: str, priv_b64: str) -> None:
    """Store the agent's private key readable by its owner only (best effort on Windows)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # O_EXCL: never overwrite an existing identity
    with os.fdopen(fd, "w") as f:
        f.write(priv_b64)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ------------------------------------------------------------------------------------------------ request signing
def canonical_request(method: str, path: str, agent_id: str, ts: str, nonce: str, body: bytes) -> bytes:
    return "\n".join([PREFIX, method.upper(), path, agent_id, ts, nonce, hashlib.sha256(body).hexdigest()]).encode()


def sign_request(priv_b64: str, agent_id: str, method: str, path: str, body: bytes, *, ts: float | None = None, nonce: str | None = None) -> dict[str, str]:
    t = str(int(ts if ts is not None else time.time()))
    n = nonce or b64(os.urandom(18)).replace("/", "_").replace("+", "-").rstrip("=")
    return {"X-UDI-Agent": agent_id, "X-UDI-Timestamp": t, "X-UDI-Nonce": n,
            "X-UDI-Signature": sign(priv_b64, canonical_request(method, path, agent_id, t, n, body))}


def check_request_signature(pub_b64: str, headers: dict[str, str], method: str, path: str, body: bytes) -> bool:
    try:
        msg = canonical_request(method, path, headers["x-udi-agent"], headers["x-udi-timestamp"], headers["x-udi-nonce"], body)
        return verify(pub_b64, headers["x-udi-signature"], msg)
    except KeyError:
        return False


def timestamp_ok(ts: str, now: float | None = None) -> bool:
    try:
        return abs((now if now is not None else time.time()) - int(ts)) <= SKEW_SECONDS
    except (TypeError, ValueError):
        return False


# ------------------------------------------------------------------------------------------------ instructions
def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sign_instruction(server_priv_b64: str, instruction: dict) -> str:
    return sign(server_priv_b64, b"UDI-RPC-V1\n" + canonical_json(instruction))


def verify_instruction(server_pub_b64: str, instruction: dict, signature_b64: str) -> bool:
    return verify(server_pub_b64, signature_b64, b"UDI-RPC-V1\n" + canonical_json(instruction))


# ------------------------------------------------------------------------------------------------ typed JSON for records
def _enc(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return v if v == v and v not in (float("inf"), float("-inf")) else {"$float": str(v)}
    if isinstance(v, dt.datetime):
        return {"$datetime": v.isoformat()}
    if isinstance(v, dt.date):
        return {"$date": v.isoformat()}
    if isinstance(v, decimal.Decimal):
        return {"$decimal": str(v)}
    if isinstance(v, (bytes, bytearray)):
        return {"$bytes": b64(bytes(v))}
    if isinstance(v, (list, tuple)):
        return [_enc(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _enc(x) for k, x in v.items()}
    return str(v)


def _dec(v: Any) -> Any:
    if isinstance(v, list):
        return [_dec(x) for x in v]
    if isinstance(v, dict):
        if len(v) == 1:
            (k, x), = v.items()
            if k == "$datetime":
                return dt.datetime.fromisoformat(x)
            if k == "$date":
                return dt.date.fromisoformat(x)
            if k == "$decimal":
                return decimal.Decimal(x)
            if k == "$bytes":
                return unb64(x)
            if k == "$float":
                return float(x)
        return {k: _dec(x) for k, x in v.items()}
    return v


def encode_records(records: list[dict]) -> list[dict]:
    return [_enc(r) for r in records]


def decode_records(records: list[dict]) -> list[dict]:
    return [_dec(r) for r in records]

"""Licence artifact: a vendor-signed JSON document, verified OFFLINE with Ed25519 public keys configured on the product.

    UDI-LIC1.<base64url(payload JSON bytes)>.<base64url(Ed25519 signature over exactly those bytes)>

* The signature is checked over the received bytes BEFORE the payload is parsed, so nothing unsigned is ever trusted.
* The product holds only PUBLIC keys (several allowed, for rotation). The vendor's private key is never in this repo,
  the database or any configuration of the product; `python -m udi.licensing` is the vendor-side tool.
* No licence value is hardcoded anywhere in the product: limits, domains, connectors and dates all come from here.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

FORMAT = "udi-licence/1"
PREFIX = "UDI-LIC1."
MAX_ARTIFACT_BYTES = 16 * 1024
ANY = "*"
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,99}$")
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_CONNECTOR = re.compile(r"^[a-z][a-z0-9_\-]{0,31}$")


class LicenceError(Exception):
    """`code` is stable and machine-readable; `message` is safe to show (never includes the artifact)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _b64d(s: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except Exception as e:  # noqa: BLE001
        raise LicenceError("MALFORMED", "licence is not valid base64") from e


def key_id(public_key_b64: str) -> str:
    return hashlib.sha256(base64.b64decode(public_key_b64)).hexdigest()[:16]


def generate_keypair() -> tuple[str, str]:
    """(private, public), each base64 of the raw 32 bytes. Vendor-side only."""
    k = Ed25519PrivateKey.generate()
    return (base64.b64encode(k.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())).decode(),
            base64.b64encode(k.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode())


def _pub(b64: str) -> Ed25519PublicKey:
    try:
        return Ed25519PublicKey.from_public_bytes(base64.b64decode(b64))
    except Exception as e:  # noqa: BLE001
        raise LicenceError("BAD_TRUST_KEY", "a configured licence public key is not a valid Ed25519 key") from e


def sign(private_key_b64: str, payload: dict) -> str:
    """Vendor-side: sign `payload` (validated first, so a bad licence cannot be issued)."""
    p = {**payload, "format": FORMAT}
    parse(p)  # raises LicenceError on any invalid field
    priv = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_key_b64))
    p["kid"] = key_id(base64.b64encode(priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode())
    raw = json.dumps(p, sort_keys=True, separators=(",", ":")).encode()
    return PREFIX + _b64e(raw) + "." + _b64e(priv.sign(raw))


@dataclass(frozen=True)
class Licence:
    licence_id: str
    licensee: str
    org_code: str
    domains: tuple[str, ...]
    max_environments: int
    worker_capacity: int
    connectors: tuple[str, ...]
    not_before: datetime
    not_after: datetime
    grace_days: int
    issued_at: datetime
    kid: str

    def allows_connector(self, ctype: str) -> bool:
        return ANY in self.connectors or ctype in self.connectors

    def allows_email(self, email: str) -> bool:
        if ANY in self.domains:
            return True
        dom = email.rsplit("@", 1)[-1].lower()
        return dom in self.domains

    def view(self) -> dict:
        return {"licence_id": self.licence_id, "licensee": self.licensee, "org_code": self.org_code, "domains": list(self.domains),
                "max_environments": self.max_environments, "worker_capacity": self.worker_capacity,
                "connectors": list(self.connectors), "not_before": self.not_before, "not_after": self.not_after,
                "grace_days": self.grace_days, "issued_at": self.issued_at, "key_id": self.kid}


def _dt(v, name: str) -> datetime:
    if not isinstance(v, str) or not v.endswith("Z"):
        raise LicenceError("INVALID_FIELD", f"{name} must be an ISO-8601 UTC time ending in Z")
    try:
        return datetime.fromisoformat(v[:-1]).replace(tzinfo=None)
    except ValueError as e:
        raise LicenceError("INVALID_FIELD", f"{name} is not a valid time") from e


def _int(v, name: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise LicenceError("INVALID_FIELD", f"{name} must be an integer from {lo} to {hi}")
    return v


def _strs(v, name: str, rx: re.Pattern, extra_any: bool, maxn: int) -> tuple[str, ...]:
    if not isinstance(v, list) or not v or len(v) > maxn or not all(isinstance(x, str) for x in v):
        raise LicenceError("INVALID_FIELD", f"{name} must be a non-empty list (at most {maxn}) of strings")
    out = tuple(dict.fromkeys(x.lower() for x in v))
    if ANY in out:
        if not extra_any or len(out) > 1:
            raise LicenceError("INVALID_FIELD", f"{name}: '*' (everything) must stand alone")
        return out
    bad = [x for x in out if not rx.match(x)]
    if bad:
        raise LicenceError("INVALID_FIELD", f"{name} has invalid entries")
    return out


def parse(d: dict) -> Licence:
    if not isinstance(d, dict):
        raise LicenceError("MALFORMED", "licence payload is not an object")
    if d.get("format") != FORMAT:
        raise LicenceError("UNSUPPORTED_FORMAT", f"unsupported licence format (this product reads {FORMAT})")
    lid = d.get("licence_id")
    if not isinstance(lid, str) or not _ID.match(lid):
        raise LicenceError("INVALID_FIELD", "licence_id is missing or invalid")
    licensee = d.get("licensee")
    if not isinstance(licensee, str) or not 1 <= len(licensee) <= 200:
        raise LicenceError("INVALID_FIELD", "licensee must be 1-200 characters")
    org = d.get("org_code")
    if not isinstance(org, str) or not _ID.match(org):
        raise LicenceError("INVALID_FIELD", "org_code is missing or invalid")
    nb, na, ia = _dt(d.get("not_before"), "not_before"), _dt(d.get("not_after"), "not_after"), _dt(d.get("issued_at"), "issued_at")
    if na <= nb:
        raise LicenceError("INVALID_FIELD", "not_after must be later than not_before")
    kid = d.get("kid", "")
    if not isinstance(kid, str) or len(kid) > 64:
        raise LicenceError("INVALID_FIELD", "kid is invalid")
    return Licence(lid, licensee, org, _strs(d.get("domains"), "domains", _DOMAIN, True, 50),
                   _int(d.get("max_environments"), "max_environments", 1, 1000), _int(d.get("worker_capacity"), "worker_capacity", 1, 10000),
                   _strs(d.get("connectors"), "connectors", _CONNECTOR, True, 100), nb, na,
                   _int(d.get("grace_days", 0), "grace_days", 0, 90), ia, kid)


def verify(artifact: str, public_keys: list[str]) -> Licence:
    """Verify the signature with any configured key, THEN parse. Raises LicenceError; never returns an unverified licence."""
    if not isinstance(artifact, str) or len(artifact.encode()) > MAX_ARTIFACT_BYTES:
        raise LicenceError("MALFORMED", "licence is missing or too large")
    a = artifact.strip()
    if not a.startswith(PREFIX) or a.count(".") != 2:
        raise LicenceError("MALFORMED", "this is not a UDI licence")
    _, body, sig = a.split(".")
    raw, sigb = _b64d(body), _b64d(sig)
    if not public_keys:
        raise LicenceError("NO_TRUST_KEY", "no licence public key is configured on this installation (UDI_LICENCE_PUBLIC_KEYS)")
    ok = False
    for k in public_keys:
        try:
            _pub(k).verify(sigb, raw)
            ok = True
            break
        except InvalidSignature:
            continue
    if not ok:
        raise LicenceError("BAD_SIGNATURE", "signature does not verify against any trusted licence key")
    try:
        d = json.loads(raw)
    except ValueError as e:
        raise LicenceError("MALFORMED", "signed payload is not valid JSON") from e
    return parse(d)


def state(lic: Licence, now: datetime) -> str:
    """NOT_YET_VALID | ACTIVE | GRACE (past not_after, inside grace_days) | EXPIRED. Entitlements apply in ACTIVE and GRACE."""
    if now < lic.not_before:
        return "NOT_YET_VALID"
    if now <= lic.not_after:
        return "ACTIVE"
    if now <= lic.not_after + timedelta(days=lic.grace_days):
        return "GRACE"
    return "EXPIRED"


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

"""Single sign-on: OpenID Connect (authorization code + PKCE) and SAML 2.0 (SP-initiated, HTTP-POST). Decisions #83-88.

Security properties (each one is tested against a hostile identity provider):
  * login CSRF: the `state` / RelayState is unguessable, single use, short lived and BOUND to the browser that started the sign-in by a cookie; a response
    arriving in any other browser, twice, or late is refused;
  * OIDC: PKCE (S256), nonce, exact issuer, audience, authorised party, expiry; only asymmetric algorithms (never `none`, never HS*: no algorithm
    confusion); the signing keys come from the provider's JWKS fetched over the SSRF-guarded channel;
  * SAML: the XML signature is verified with signxml against the configured IdP certificate(s) and ONLY data from the signed element is used (signature
    wrapping); the response must answer a request UDI made (InResponseTo), be addressed to us (Destination / Recipient / Audience), be within its validity
    window, come from the configured issuer, and each assertion id is accepted once; DOCTYPE/entities and encrypted assertions are refused;
  * accounts are matched by the provider's stable SUBJECT, not by e-mail: the first sign-in links an existing user by a VERIFIED e-mail within the allowed
    domains, or (if enabled) creates one; nothing is ever linked across organisations;
  * the session token never appears in a URL: the browser receives a one-time code and trades it for the token itself."""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets as pysecrets
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from xml.sax.saxutils import escape

import httpx
import jwt
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from udi.notifications.safety import UnsafeDestination, check_url
from udi.platform import models as m

STATE_TTL = 600
EXCHANGE_TTL = 60
SKEW = 60
DISCOVERY_TTL = 3600
OIDC_ALGS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"]
_STATE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
NS = {"samlp": "urn:oasis:names:tc:SAML:2.0:protocol", "saml": "urn:oasis:names:tc:SAML:2.0:assertion", "ds": "http://www.w3.org/2000/09/xmldsig#"}


class SsoError(Exception):
    """`code` is short and safe to show to the browser; `detail` is for the audit trail only."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code, self.detail = code, detail


@dataclass
class Net:
    allow_private: bool = False
    allow_http: bool = False


@dataclass
class Identity:
    subject: str
    email: str = ""
    email_verified: bool = False
    name: str = ""
    groups: list[str] = field(default_factory=list)


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def sha(x: str) -> str:
    return hashlib.sha256(x.encode()).hexdigest()


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def safe_return_to(v: str | None) -> str:
    """Only a path on THIS site: never a full URL, never protocol-relative (//host), never a backslash trick."""
    v = (v or "/").strip()
    return v if v.startswith("/") and not v.startswith("//") and "\\" not in v and ":" not in v.split("?")[0] and len(v) <= 300 and "\r" not in v and "\n" not in v else "/"


# ---------------------------------------------------------------------------------------------------- guarded HTTP
def _fetch(url: str, net: Net, *, data: dict | None = None, auth: tuple[str, str] | None = None, max_bytes: int = 1 << 20) -> dict:
    try:
        check_url(url, net.allow_private, net.allow_http)  # SSRF guard: the same rules as webhooks
    except UnsafeDestination as e:
        raise SsoError("idp_unreachable", f"destination refused: {e}") from e
    try:
        with httpx.Client(timeout=10.0, follow_redirects=False, trust_env=False) as c:
            r = c.post(url, data=data, auth=auth, headers={"Accept": "application/json"}) if data is not None else c.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise SsoError("idp_unreachable", type(e).__name__) from e
    if r.status_code != 200 or len(r.content) > max_bytes:
        raise SsoError("idp_error", f"HTTP {r.status_code}")
    try:
        out = r.json()
    except ValueError as e:
        raise SsoError("idp_error", "not JSON") from e
    if not isinstance(out, dict):
        raise SsoError("idp_error", "unexpected JSON shape")
    return out


# ---------------------------------------------------------------------------------------------------- OpenID Connect
def discovery(p: m.SsoProvider, net: Net, force: bool = False) -> dict:
    d = p.discovery or {}
    if not force and d.get("fetched_at") and time.time() - d["fetched_at"] < DISCOVERY_TTL:
        return d
    doc = _fetch(p.issuer.rstrip("/") + "/.well-known/openid-configuration", net)
    if doc.get("issuer") != p.issuer:  # exact match, as the spec requires: a different issuer here is an impersonation attempt
        raise SsoError("idp_error", "issuer in the discovery document does not match the configured issuer")
    out = {k: doc.get(k) for k in ("authorization_endpoint", "token_endpoint", "jwks_uri", "token_endpoint_auth_methods_supported", "code_challenge_methods_supported")}
    for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(out[k], str) or not out[k]:
            raise SsoError("idp_error", f"discovery document has no {k}")
        try:
            check_url(out[k], net.allow_private, net.allow_http)
        except UnsafeDestination as e:
            raise SsoError("idp_unreachable", f"{k}: {e}") from e
    out["fetched_at"] = time.time()
    p.discovery = out
    return out


_JWKS: dict[str, tuple[float, dict]] = {}


def _signing_key(p: m.SsoProvider, net: Net, kid: str | None):
    uri = discovery(p, net)["jwks_uri"]
    for attempt in (0, 1):  # a key the cache does not know yet means the IdP rotated: refetch once
        cached = _JWKS.get(uri)
        if attempt == 1 or not cached or time.time() - cached[0] > 600:
            _JWKS[uri] = (time.time(), _fetch(uri, net))
        keys = jwt.PyJWKSet.from_dict(_JWKS[uri][1]).keys
        match = [k for k in keys if (kid and k.key_id == kid) or (not kid and len(keys) == 1)]
        if match:
            return match[0].key
    raise SsoError("token_invalid", "signing key not found")


def oidc_start(db: Session, p: m.SsoProvider, net: Net, redirect_uri: str, return_to: str) -> tuple[str, str]:
    d = discovery(p, net)
    state, nonce, verifier, binding = pysecrets.token_urlsafe(32), pysecrets.token_urlsafe(24), pysecrets.token_urlsafe(48), pysecrets.token_urlsafe(24)
    db.add(m.SsoTransaction(id=state, provider_id=p.id, binding_hash=sha(binding), nonce=nonce, code_verifier=verifier, return_to=safe_return_to(return_to),
                            created_at=now(), expires_at=now() + timedelta(seconds=STATE_TTL)))
    q = {"response_type": "code", "client_id": p.client_id, "redirect_uri": redirect_uri, "scope": p.scopes, "state": state, "nonce": nonce,
         "code_challenge": b64url(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256"}
    ep = d["authorization_endpoint"]
    return ep + ("&" if "?" in ep else "?") + urlencode(q), binding


def take_transaction(db: Session, state: str | None, binding: str | None) -> m.SsoTransaction:
    """Consume a sign-in attempt: it must exist, be unused, unexpired and belong to THIS browser. It is marked used first, so even a failed attempt cannot be retried."""
    if not state or not _STATE.match(state):
        raise SsoError("state_invalid", "malformed or missing state")
    tx = db.get(m.SsoTransaction, state)
    if not tx:
        raise SsoError("state_invalid", "unknown state")
    n = db.execute(update(m.SsoTransaction).where(m.SsoTransaction.id == state, m.SsoTransaction.used_at.is_(None), m.SsoTransaction.expires_at > now()).values(used_at=now())).rowcount
    db.commit()  # committed NOW: a refused attempt (wrong browser, replay) must still spend the state, which a later rollback would otherwise undo
    if not n:
        raise SsoError("state_invalid", "state already used or expired")
    if not binding or not hmac.compare_digest(sha(binding), tx.binding_hash):
        raise SsoError("state_invalid", "the sign-in was not started in this browser")
    return tx


def oidc_identity(p: m.SsoProvider, net: Net, client_secret: str | None, tx: m.SsoTransaction, code: str, redirect_uri: str) -> Identity:
    d = discovery(p, net)
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "client_id": p.client_id, "code_verifier": tx.code_verifier}
    auth = None
    if client_secret:
        methods = d.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        if "client_secret_basic" in methods:
            auth = (p.client_id, client_secret)
        else:
            data["client_secret"] = client_secret
    tok = _fetch(d["token_endpoint"], net, data=data, auth=auth)
    idt = tok.get("id_token")
    if not isinstance(idt, str):
        raise SsoError("token_failed", "no id_token in the token response")
    try:
        hdr = jwt.get_unverified_header(idt)
        alg = hdr.get("alg")
        if alg not in OIDC_ALGS:  # refuses "none" and every HMAC algorithm (a public key must never be usable as an HMAC secret)
            raise SsoError("token_invalid", f"algorithm {alg} is not accepted")
        key = _signing_key(p, net, hdr.get("kid"))
        c = jwt.decode(idt, key, algorithms=[alg], audience=p.client_id, issuer=p.issuer, leeway=SKEW, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    except SsoError:
        raise
    except jwt.PyJWTError as e:
        raise SsoError("token_invalid", type(e).__name__) from e
    if not hmac.compare_digest(str(c.get("nonce", "")), tx.nonce):
        raise SsoError("token_invalid", "nonce mismatch")
    aud = c.get("aud")
    if isinstance(aud, list) and len(aud) > 1 and c.get("azp") != p.client_id:
        raise SsoError("token_invalid", "authorised party mismatch")
    groups = c.get(p.group_claim) if p.group_claim else []
    verified = c.get("email_verified")
    return Identity(subject=str(c["sub"]), email=str(c.get(p.email_claim) or "").strip(), email_verified=verified is True or str(verified).lower() == "true",
                    name=str(c.get("name") or "")[:200], groups=[str(g) for g in (groups if isinstance(groups, list) else [groups] if groups else [])])


# ---------------------------------------------------------------------------------------------------- SAML 2.0
def saml_start(db: Session, p: m.SsoProvider, acs_url: str, return_to: str) -> tuple[str, str]:
    rid = "_" + pysecrets.token_hex(16)
    state, binding = pysecrets.token_urlsafe(32), pysecrets.token_urlsafe(24)
    db.add(m.SsoTransaction(id=state, provider_id=p.id, binding_hash=sha(binding), request_id=rid, return_to=safe_return_to(return_to), created_at=now(),
                            expires_at=now() + timedelta(seconds=STATE_TTL)))
    xml = (f'<samlp:AuthnRequest xmlns:samlp="{NS["samlp"]}" xmlns:saml="{NS["saml"]}" ID="{rid}" Version="2.0" IssueInstant="{now().strftime("%Y-%m-%dT%H:%M:%SZ")}" '
           f'Destination="{escape(p.idp_sso_url, {chr(34): "&quot;"})}" ProtocolBinding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
           f'AssertionConsumerServiceURL="{escape(acs_url, {chr(34): "&quot;"})}"><saml:Issuer>{escape(p.sp_entity_id)}</saml:Issuer>'
           f'<samlp:NameIDPolicy Format="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress" AllowCreate="true"/></samlp:AuthnRequest>')
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    deflated = co.compress(xml.encode()) + co.flush()  # HTTP-Redirect binding: raw DEFLATE, then base64
    sep = "&" if "?" in p.idp_sso_url else "?"
    return p.idp_sso_url + sep + urlencode({"SAMLRequest": base64.b64encode(deflated).decode(), "RelayState": state}), binding


def sp_metadata(p: m.SsoProvider, acs_url: str) -> str:
    return (f'<?xml version="1.0"?><md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" entityID="{escape(p.sp_entity_id, {chr(34): "&quot;"})}">'
            f'<md:SPSSODescriptor AuthnRequestsSigned="false" WantAssertionsSigned="true" protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">'
            f'<md:NameIDFormat>urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress</md:NameIDFormat>'
            f'<md:AssertionConsumerService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" Location="{escape(acs_url, {chr(34): "&quot;"})}" index="0" isDefault="true"/>'
            f'</md:SPSSODescriptor></md:EntityDescriptor>')


def _ts(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError as e:
        raise SsoError("saml_invalid", "bad timestamp") from e


def saml_identity(db: Session, p: m.SsoProvider, response_b64: str, tx: m.SsoTransaction, acs_url: str) -> Identity:
    from lxml import etree
    from signxml import XMLVerifier
    try:
        raw = base64.b64decode(response_b64, validate=True)
    except Exception as e:  # noqa: BLE001
        raise SsoError("saml_invalid", "not base64") from e
    if len(raw) > (1 << 20):
        raise SsoError("saml_invalid", "response too large")
    low = raw.lower()
    if b"<!doctype" in low or b"<!entity" in low:  # a SAML response never needs a DTD: this is how XXE and entity bombs arrive
        raise SsoError("saml_invalid", "DTD / entities are not allowed")
    try:
        root = etree.fromstring(raw, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False, huge_tree=False, remove_comments=True))
    except etree.XMLSyntaxError as e:
        raise SsoError("saml_invalid", "malformed XML") from e
    if root.tag != f"{{{NS['samlp']}}}Response":
        raise SsoError("saml_invalid", "not a SAML Response")
    if root.find(".//saml:EncryptedAssertion", NS) is not None:
        raise SsoError("saml_invalid", "encrypted assertions are not supported")
    if len(root.findall(".//ds:Signature", NS)) != 1:
        raise SsoError("saml_invalid", "exactly one signature is required (on the response or on the assertion)")
    signed = None
    last: Exception | None = None
    for cert in p.idp_certificates or []:
        try:  # signxml refuses weak digests/signatures (SHA-1) by default and returns the element that was ACTUALLY signed
            signed = XMLVerifier().verify(root, x509_cert=cert, expect_references=1).signed_xml
            break
        except Exception as e:  # noqa: BLE001 - any verification failure: try the next certificate, else refuse
            last = e
    if signed is None:
        raise SsoError("saml_invalid", f"signature verification failed ({type(last).__name__ if last else 'no certificate configured'})")
    tag = etree.QName(signed).localname
    if tag == "Response":
        if signed.find("samlp:Status/samlp:StatusCode", NS) is None or signed.find("samlp:Status/samlp:StatusCode", NS).get("Value") != "urn:oasis:names:tc:SAML:2.0:status:Success":
            raise SsoError("idp_error", "the identity provider reported a failure")
        if signed.get("Destination") not in (None, acs_url) or signed.get("Destination") is None:
            raise SsoError("saml_invalid", "response is not addressed to this service")
        if signed.get("InResponseTo") != tx.request_id:
            raise SsoError("saml_invalid", "response does not answer our request")
        assertions = signed.findall("saml:Assertion", NS)
    elif tag == "Assertion":
        assertions = [signed]
    else:
        raise SsoError("saml_invalid", "the signature covers an unexpected element")
    if len(assertions) != 1:
        raise SsoError("saml_invalid", "exactly one assertion is required")
    a = assertions[0]
    if (a.findtext("saml:Issuer", namespaces=NS) or "").strip() != p.idp_entity_id:
        raise SsoError("saml_invalid", "unexpected issuer")
    t = now()
    cond = a.find("saml:Conditions", NS)
    if cond is None:
        raise SsoError("saml_invalid", "no conditions")
    nb, na = _ts(cond.get("NotBefore")), _ts(cond.get("NotOnOrAfter"))
    if (nb and nb > t + timedelta(seconds=SKEW)) or not na or na <= t - timedelta(seconds=SKEW):
        raise SsoError("saml_invalid", "assertion is not valid now")
    auds = [(x.text or "").strip() for x in cond.findall("saml:AudienceRestriction/saml:Audience", NS)]
    if p.sp_entity_id not in auds:
        raise SsoError("saml_invalid", "assertion is not intended for this service")
    scd = a.find("saml:Subject/saml:SubjectConfirmation/saml:SubjectConfirmationData", NS)
    sc = a.find("saml:Subject/saml:SubjectConfirmation", NS)
    if scd is None or sc is None or sc.get("Method") != "urn:oasis:names:tc:SAML:2.0:cm:bearer":
        raise SsoError("saml_invalid", "no bearer subject confirmation")
    if scd.get("Recipient") != acs_url or scd.get("InResponseTo") != tx.request_id:
        raise SsoError("saml_invalid", "subject confirmation is for another recipient or request")
    sna = _ts(scd.get("NotOnOrAfter"))
    if not sna or sna <= t - timedelta(seconds=SKEW):
        raise SsoError("saml_invalid", "subject confirmation expired")
    aid = a.get("ID")
    if not aid:
        raise SsoError("saml_invalid", "assertion has no id")
    try:  # each assertion once: a captured response cannot be replayed
        db.add(m.SsoAssertion(id=sha(p.id + ":" + aid), provider_id=p.id, expires_at=na + timedelta(seconds=SKEW)))
        db.flush()
    except IntegrityError as e:
        db.rollback()
        raise SsoError("saml_invalid", "assertion replayed") from e
    nameid = (a.findtext("saml:Subject/saml:NameID", namespaces=NS) or "").strip()
    if not nameid:
        raise SsoError("saml_invalid", "no NameID")
    attrs: dict[str, list[str]] = {}
    for at in a.findall("saml:AttributeStatement/saml:Attribute", NS):
        attrs.setdefault(at.get("Name", ""), []).extend((v.text or "").strip() for v in at.findall("saml:AttributeValue", NS))
    email = (attrs.get(p.email_claim) or [""])[0] or (nameid if "@" in nameid else "")
    return Identity(subject=nameid, email=email, email_verified=True, name=(attrs.get("displayName") or attrs.get("name") or [""])[0][:200],
                    groups=attrs.get(p.group_claim, []) if p.group_claim else [])


# ---------------------------------------------------------------------------------------------------- mapping an identity to a user
def resolve_user(db: Session, p: m.SsoProvider, ident: Identity) -> tuple[m.User, bool]:
    """-> (user, created). Raises SsoError with a short code. The caller applies licence limits to a newly created user."""
    domain = ident.email.rsplit("@", 1)[-1].lower() if "@" in ident.email else ""
    allowed = [d.lower() for d in (p.allowed_domains or [])]
    link = db.scalar(select(m.UserIdentity).where(m.UserIdentity.provider_id == p.id, m.UserIdentity.subject == ident.subject))
    if link:
        user = db.get(m.User, link.user_id)
        if not user or not user.is_active or user.org_id != p.org_id:
            raise SsoError("account_disabled", "linked account is inactive")
        if allowed and domain and domain not in allowed:
            raise SsoError("domain_not_allowed", f"domain {domain}")
        link.last_login_at = now()
        return user, False
    if p.require_verified_email and not ident.email_verified:
        raise SsoError("unverified_email", "the provider did not verify the e-mail address")
    if not ident.email or "@" not in ident.email:
        raise SsoError("no_email", "the provider sent no e-mail address")
    if allowed and domain not in allowed:
        raise SsoError("domain_not_allowed", f"domain {domain}")
    user = db.scalar(select(m.User).where(m.User.email == ident.email.lower()))
    created = False
    if user is not None:
        if user.org_id != p.org_id:
            raise SsoError("no_account", "that address belongs to another organisation")  # never link across organisations
        if not user.is_active:
            raise SsoError("account_disabled", "account is inactive")
        if db.scalar(select(m.UserIdentity.id).where(m.UserIdentity.user_id == user.id, m.UserIdentity.provider_id == p.id)):
            raise SsoError("identity_conflict", "that account is already linked to a different person at this provider")  # e-mail re-use must not hand over a linked account
    elif p.jit_provisioning and allowed and p.default_role:
        user = m.User(org_id=p.org_id, email=ident.email.lower(), display_name=ident.name, password_hash="")
        db.add(user)
        db.flush()
        roles = {p.default_role} | {r for g, r in (p.group_role_map or {}).items() if g in ident.groups}
        for rn in sorted(roles):
            role = db.scalar(select(m.Role).where(m.Role.name == rn))
            if role:
                db.add(m.UserRoleAssignment(user_id=user.id, role_id=role.id, environment_id=None))
        created = True
    else:
        raise SsoError("no_account", "no matching account and automatic creation is off")
    db.add(m.UserIdentity(user_id=user.id, provider_id=p.id, subject=ident.subject, email_at_link=ident.email.lower(), linked_at=now(), last_login_at=now()))
    db.flush()
    return user, created


def new_exchange(db: Session, user_id: str, method: str, return_to: str) -> str:
    code = pysecrets.token_urlsafe(32)
    db.add(m.SsoExchange(id=sha(code), user_id=user_id, method=method, return_to=return_to, created_at=now(), expires_at=now() + timedelta(seconds=EXCHANGE_TTL)))
    return code


def take_exchange(db: Session, code: str) -> m.SsoExchange:
    if not code or len(code) > 100:
        raise SsoError("exchange_invalid", "bad code")
    row = db.get(m.SsoExchange, sha(code))
    n = db.execute(update(m.SsoExchange).where(m.SsoExchange.id == sha(code), m.SsoExchange.used_at.is_(None), m.SsoExchange.expires_at > now()).values(used_at=now())).rowcount if row else 0
    if not n:
        raise SsoError("exchange_invalid", "unknown, used or expired code")
    return row


def purge(db: Session) -> None:
    """Housekeeping: finished or expired transient rows."""
    t = now() - timedelta(hours=1)
    for model, col in ((m.SsoTransaction, m.SsoTransaction.expires_at), (m.SsoExchange, m.SsoExchange.expires_at), (m.SsoAssertion, m.SsoAssertion.expires_at)):
        db.query(model).filter(col < t).delete(synchronize_session=False)

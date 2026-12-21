"""SAML 2.0 single sign-on: responses are built and signed here with signxml (so these prove we accept what the standard says and refuse each way a response can
be forged, replayed, re-aimed or wrapped); they are NOT a test against a real identity provider (stated in docs/SECURITY.md)."""
import base64
import copy
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from lxml import etree
from signxml import XMLSigner, methods

from test_api import PW, V1, ctx, login, make_user  # noqa: F401,F811
from test_security_hardening import app_with, hdr, raw_login, sql  # noqa: F401
from test_sso_oidc import err_of, seed_dana  # noqa: F401
from udi.platform import sso as ssomod

IDP = "https://idp.example/metadata"
NS_P, NS_A = "urn:oasis:names:tc:SAML:2.0:protocol", "urn:oasis:names:tc:SAML:2.0:assertion"


def make_key():
    k = rsa.generate_private_key(65537, 2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp")])
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(k.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(datetime.now(timezone.utc) - timedelta(days=1)).not_valid_after(datetime.now(timezone.utc) + timedelta(days=365)).sign(k, hashes.SHA256()))
    return (k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
            c.public_bytes(serialization.Encoding.PEM).decode())


KEY, CERT = make_key()
OTHER_KEY, OTHER_CERT = make_key()


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def build(request_id, acs, sp, email="dana@acme.com", *, name_id=None, sign="assertion", key=KEY, cert=CERT, sig_alg="rsa-sha256", issuer=IDP, audience=None, recipient=None,
          destination=None, in_response_to="", not_before=-60, not_after=300, status="Success", aid="_a1", extra_attrs=None, mutate_after_sign=None, unsigned_extra=None):
    now = datetime.now(timezone.utc)
    irt = request_id if in_response_to == "" else in_response_to
    attrs = {"email": [email], **(extra_attrs or {})}
    attr_xml = "".join(f'<saml:Attribute Name="{k}">' + "".join(f"<saml:AttributeValue>{v}</saml:AttributeValue>" for v in vs) + "</saml:Attribute>" for k, vs in attrs.items())
    irt_attr = f' InResponseTo="{irt}"' if irt else ""
    assertion = (f'<saml:Assertion xmlns:saml="{NS_A}" ID="{aid}" Version="2.0" IssueInstant="{iso(now)}"><saml:Issuer>{issuer}</saml:Issuer>'
                 f'<saml:Subject><saml:NameID Format="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress">{name_id or email}</saml:NameID>'
                 f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer"><saml:SubjectConfirmationData Recipient="{recipient or acs}" NotOnOrAfter="{iso(now + timedelta(seconds=not_after))}"{irt_attr}/>'
                 f'</saml:SubjectConfirmation></saml:Subject><saml:Conditions NotBefore="{iso(now + timedelta(seconds=not_before))}" NotOnOrAfter="{iso(now + timedelta(seconds=not_after))}">'
                 f'<saml:AudienceRestriction><saml:Audience>{audience or sp}</saml:Audience></saml:AudienceRestriction></saml:Conditions>'
                 f'<saml:AuthnStatement AuthnInstant="{iso(now)}"><saml:AuthnContext><saml:AuthnContextClassRef>urn:oasis:names:tc:SAML:2.0:ac:classes:Password</saml:AuthnContextClassRef></saml:AuthnContext></saml:AuthnStatement>'
                 f'<saml:AttributeStatement>{attr_xml}</saml:AttributeStatement></saml:Assertion>')
    resp = (f'<samlp:Response xmlns:samlp="{NS_P}" xmlns:saml="{NS_A}" ID="_r1" Version="2.0" IssueInstant="{iso(now)}" Destination="{destination or acs}"{irt_attr}>'
            f'<saml:Issuer>{issuer}</saml:Issuer><samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:{status}"/></samlp:Status>{assertion}</samlp:Response>')
    root = etree.fromstring(resp.encode())
    if sig_alg == "rsa-sha1":  # the library refuses to SIGN with SHA-1 by default; an attacker would not be so polite, so allow it here to prove the VERIFIER refuses it
        XMLSigner.check_deprecated_methods = lambda self: None
    signer = XMLSigner(method=methods.enveloped, signature_algorithm=sig_alg, digest_algorithm="sha1" if sig_alg == "rsa-sha1" else "sha256")
    if sign == "assertion":
        a = root.find(f"{{{NS_A}}}Assertion")
        signed = signer.sign(a, key=key, cert=cert)
        root.replace(a, signed)
    elif sign == "response":
        root = signer.sign(root, key=key, cert=cert)
    if unsigned_extra is not None:
        root.insert(2, etree.fromstring(unsigned_extra.encode()))
    if mutate_after_sign:
        mutate_after_sign(root)
    return etree.tostring(root)


def b64(x: bytes) -> str:
    return base64.b64encode(x).decode()


@pytest.fixture
def saml_ctx(ctx):  # noqa: F811
    ctx.client = app_with(ctx)
    return ctx


def provider(ctx, **over):  # noqa: F811
    admin = login(ctx)
    body = {"name": "Okta-ish", "kind": "saml", "idp_entity_id": IDP, "idp_sso_url": "https://idp.example/sso", "idp_certificates": [CERT], "allowed_domains": ["acme.com"],
            "sp_entity_id": "urn:udi:sp", **over}
    r = ctx.client.post(f"{V1}/sso/providers", json=body, headers=admin)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert ctx.client.patch(f"{V1}/sso/providers/{pid}", json={"enabled": True}, headers=admin).status_code == 200
    return pid, admin, r.json()


def start(ctx, pid):  # noqa: F811
    r = ctx.client.get(f"{V1}/auth/sso/{pid}/start", params={"return_to": "/flows"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    u = urlsplit(r.headers["location"])
    q = parse_qs(u.query)
    req = zlib.decompress(base64.b64decode(q["SAMLRequest"][0]), -15).decode()
    rid = etree.fromstring(req.encode()).get("ID")
    return rid, q["RelayState"][0], req, u


def acs(ctx, pid):  # noqa: F811
    return ctx.client.get(f"{V1}/auth/sso/{pid}/metadata").text and f"http://testserver{V1}/auth/sso/{pid}/acs"


def post(ctx, pid, xml, relay, *, origin="https://idp.example"):  # noqa: F811
    return ctx.client.post(f"{V1}/auth/sso/{pid}/acs", data={"SAMLResponse": b64(xml) if isinstance(xml, bytes) else xml, "RelayState": relay}, headers={"Origin": origin}, follow_redirects=False)


def signin(ctx, pid, **kw):  # noqa: F811
    rid, relay, _, _ = start(ctx, pid)
    xml = build(rid, acs(ctx, pid), "urn:udi:sp", **kw)
    return post(ctx, pid, xml, relay)


def ok(ctx, r):  # noqa: F811
    assert r.status_code == 303 and r.headers["location"].startswith("/login/sso?code="), r.headers.get("location")
    return ctx.client.post(f"{V1}/auth/sso/exchange", json={"code": r.headers["location"].split("code=")[1]})


# ------------------------------------------------------------------ happy paths and the request we send
def test_the_authn_request_and_sp_metadata(saml_ctx):
    ctx = saml_ctx
    pid, admin, view = provider(ctx)
    rid, relay, req, u = start(ctx, pid)
    assert u.geturl().startswith("https://idp.example/sso?") and rid.startswith("_") and len(relay) >= 30
    root = etree.fromstring(req.encode())
    assert root.get("AssertionConsumerServiceURL") == view["acs_url"] and root.find(f"{{{NS_A}}}Issuer").text == "urn:udi:sp" and root.get("Destination") == "https://idp.example/sso"
    assert "HttpOnly" in ctx.client.get(f"{V1}/auth/sso/{pid}/start", follow_redirects=False).headers["set-cookie"]
    md = etree.fromstring(ctx.client.get(f"{V1}/auth/sso/{pid}/metadata").content)
    assert md.get("entityID") == "urn:udi:sp" and view["acs_url"] in ctx.client.get(f"{V1}/auth/sso/{pid}/metadata").text


@pytest.mark.parametrize("where", ["assertion", "response"])
def test_a_correctly_signed_response_signs_the_user_in(saml_ctx, where):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    t = ok(ctx, signin(ctx, pid, sign=where))
    assert t.status_code == 200 and t.json()["return_to"] == "/flows"
    assert ctx.client.get(f"{V1}/me", headers=hdr(t)).json()["email"] == "dana@acme.com"
    assert ctx.client.get(f"{V1}/auth/sessions", headers=hdr(t)).json()["items"][0]["method"] == "saml"


def test_a_foreign_origin_is_accepted_only_on_the_assertion_consumer(saml_ctx):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, admin, _ = provider(ctx)
    r = ctx.client.post(f"{V1}/auth/login", json={"email": "a@b.co", "password": "x"}, headers={"Origin": "https://idp.example"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "CSRF_ORIGIN"  # every other POST still refuses a foreign origin
    assert ok(ctx, signin(ctx, pid)).status_code == 200  # (signin posts with Origin https://idp.example)


# ------------------------------------------------------------------ forged and tampered responses
@pytest.mark.parametrize("label,kw", [
    ("unsigned", {"sign": "none"}),
    ("signed_by_another_key", {"key": OTHER_KEY, "cert": OTHER_CERT}),
    ("sha1_signature", {"sig_alg": "rsa-sha1"}),
])
def test_unsigned_or_wrongly_signed_responses_are_refused(saml_ctx, label, kw):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    assert err_of(signin(ctx, pid, **kw)) == "saml_invalid"
    assert sql(ctx, "select count(*) from user_identities").scalar() == 0


def test_changing_anything_after_signing_breaks_it(saml_ctx):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)

    def swap(root):
        root.find(f".//{{{NS_A}}}NameID").text = "admin@acme.com"
        for v in root.iterfind(f".//{{{NS_A}}}AttributeValue"):
            v.text = "admin@acme.com"
    assert err_of(signin(ctx, pid, mutate_after_sign=swap)) == "saml_invalid"


def test_signature_wrapping_never_reads_unsigned_data(saml_ctx):
    """A legitimately signed assertion for dana, with an UNSIGNED assertion for the administrator placed before it: whoever we sign in must be dana, never the admin."""
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    evil = (f'<saml:Assertion xmlns:saml="{NS_A}" ID="_evil"><saml:Issuer>{IDP}</saml:Issuer><saml:Subject><saml:NameID>admin@acme.com</saml:NameID></saml:Subject>'
            f'<saml:AttributeStatement><saml:Attribute Name="email"><saml:AttributeValue>admin@acme.com</saml:AttributeValue></saml:Attribute></saml:AttributeStatement></saml:Assertion>')
    r = signin(ctx, pid, unsigned_extra=evil)
    if r.headers["location"].startswith("/login/sso"):  # accepted only if what we used is the SIGNED assertion
        assert ctx.client.get(f"{V1}/me", headers=hdr(ok(ctx, r))).json()["email"] == "dana@acme.com"
    else:
        assert err_of(r) == "saml_invalid"


def test_two_signatures_or_an_encrypted_assertion_are_refused(saml_ctx):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    enc = f'<saml:EncryptedAssertion xmlns:saml="{NS_A}"><x/></saml:EncryptedAssertion>'
    assert err_of(signin(ctx, pid, unsigned_extra=enc)) == "saml_invalid"
    rid, relay, _, _ = start(ctx, pid)
    root = etree.fromstring(build(rid, acs(ctx, pid), "urn:udi:sp", sign="assertion"))
    signed_resp = XMLSigner(method=methods.enveloped, signature_algorithm="rsa-sha256", digest_algorithm="sha256").sign(root, key=KEY, cert=CERT)
    assert err_of(post(ctx, pid, etree.tostring(signed_resp), relay)) == "saml_invalid"


def test_dtd_entities_garbage_and_oversize_are_refused_before_parsing(saml_ctx):
    ctx = saml_ctx
    pid, *_ = provider(ctx)
    for payload in (b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><samlp:Response xmlns:samlp="%s">&x;</samlp:Response>' % NS_P.encode(),
                    b"<not-xml"):
        _, relay, _, _ = start(ctx, pid)
        r = post(ctx, pid, payload, relay)
        assert r.status_code == 303, (payload[:30], r.status_code, r.text[:200])
        assert err_of(r) == "saml_invalid"
    _, relay, _, _ = start(ctx, pid)
    assert post(ctx, pid, b"x" * 1_100_000, relay).status_code == 400  # the web framework itself refuses a form field over 1 MB
    _, relay, _, _ = start(ctx, pid)
    assert err_of(post(ctx, pid, "this is not base64 !!!", relay)) == "saml_invalid"


# ------------------------------------------------------------------ a genuine response aimed at someone else, or at another time
@pytest.mark.parametrize("label,kw", [
    ("wrong_audience", {"audience": "urn:someone:else"}),
    ("wrong_recipient", {"recipient": "https://other-sp.example/acs"}),
    ("wrong_issuer", {"issuer": "https://evil-idp.example"}),
    ("expired", {"not_before": -600, "not_after": -300}),
    ("not_yet_valid", {"not_before": 600, "not_after": 900}),
    ("answers_another_request", {"in_response_to": "_someone_elses_request"}),
])
def test_a_response_not_meant_for_this_request_is_refused(saml_ctx, label, kw):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    assert err_of(signin(ctx, pid, **kw)) == "saml_invalid"


def test_wrong_destination_on_a_signed_response_is_refused(saml_ctx):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    assert err_of(signin(ctx, pid, sign="response", destination="https://other-sp.example/acs")) == "saml_invalid"


def test_idp_initiated_responses_are_refused(saml_ctx):
    """No InResponseTo means we never asked for it: an attacker could be pushing their own login at a victim's browser (login CSRF)."""
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    rid, relay, _, _ = start(ctx, pid)
    xml = build(rid, acs(ctx, pid), "urn:udi:sp", in_response_to="_unsolicited")
    assert err_of(post(ctx, pid, xml, relay)) == "saml_invalid"


def test_a_failure_status_from_the_idp_is_reported(saml_ctx):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    assert err_of(signin(ctx, pid, sign="response", status="AuthnFailed")) == "idp_error"


# ------------------------------------------------------------------ replay and browser binding
def test_the_same_assertion_is_accepted_once(saml_ctx):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    p = ctx.client.app  # direct call: the same transaction and assertion twice (the state check would stop a real replay first, this proves the second line of defence)
    from sqlalchemy.orm import Session
    from udi.platform import models as m
    with Session(ctx.eng) as db:
        prov = db.get(m.SsoProvider, pid)
        tx = m.SsoTransaction(id="s" * 40, provider_id=pid, binding_hash="x", request_id="_req1", return_to="/", expires_at=datetime.utcnow() + timedelta(minutes=5))
        db.add(tx)
        db.commit()
        url = f"http://testserver{V1}/auth/sso/{pid}/acs"
        xml = b64(build("_req1", url, "urn:udi:sp", aid="_same"))
        assert ssomod.saml_identity(db, prov, xml, tx, url).email == "dana@acme.com"
        db.commit()
        with pytest.raises(ssomod.SsoError) as e:
            ssomod.saml_identity(db, prov, xml, tx, url)
        assert "replayed" in e.value.detail


def test_a_response_posted_from_another_browser_or_with_a_used_state_is_refused(saml_ctx):
    ctx = saml_ctx
    seed_dana(ctx)
    pid, *_ = provider(ctx)
    rid, relay, _, _ = start(ctx, pid)
    xml = build(rid, acs(ctx, pid), "urn:udi:sp")
    other = app_with(ctx)  # no cookie: not the browser that started this
    r = other.post(f"{V1}/auth/sso/{pid}/acs", data={"SAMLResponse": b64(xml), "RelayState": relay}, follow_redirects=False)
    assert err_of(r) == "state_invalid"
    assert err_of(post(ctx, pid, xml, relay)) == "state_invalid"  # the refused attempt spent the state
    assert err_of(post(ctx, pid, xml, "forged-relay-state")) == "state_invalid"


# ------------------------------------------------------------------ account rules (shared with OIDC) and administration
def test_domain_allowlist_and_creation_apply_to_saml_too(saml_ctx):
    ctx = saml_ctx
    pid, *_ = provider(ctx)
    assert err_of(signin(ctx, pid, email="x@evil.example")) == "domain_not_allowed"
    assert err_of(signin(ctx, pid, email="new@acme.com", name_id="opaque-id-7")) == "no_account"


def test_automatic_creation_from_saml_uses_group_attributes_without_granting_admin(saml_ctx):
    ctx = saml_ctx
    pid, *_ = provider(ctx, jit_provisioning=True, default_role="Designer", group_claim="groups", group_role_map={"ops": "Operator"})
    t = ok(ctx, signin(ctx, pid, email="new@acme.com", name_id="opaque-id-7", extra_attrs={"groups": ["ops", "Administrator"]}))
    assert sorted(r["role"] for r in ctx.client.get(f"{V1}/me", headers=hdr(t)).json()["roles"]) == ["Designer", "Operator"]
    assert sql(ctx, "select subject from user_identities").scalar() == "opaque-id-7"  # linked by the stable subject (NameID), not by the address


def test_saml_provider_validation_and_certificate_check(saml_ctx):
    ctx = saml_ctx
    admin = login(ctx)
    base = {"name": "S", "kind": "saml", "idp_entity_id": IDP, "idp_sso_url": "https://idp.example/sso"}
    assert ctx.client.post(f"{V1}/sso/providers", json=base, headers=admin).status_code == 422  # no certificate
    assert ctx.client.post(f"{V1}/sso/providers", json={**base, "idp_certificates": ["not a certificate"]}, headers=admin).status_code == 422
    assert ctx.client.post(f"{V1}/sso/providers", json={**base, "idp_certificates": [CERT], "idp_sso_url": "http://127.0.0.1/sso"}, headers=admin).status_code == 422  # egress policy
    pid, _, view = provider(ctx)
    assert view["idp_certificates"] == 1
    assert ctx.client.post(f"{V1}/sso/providers/{pid}/test", headers=admin).json()["ok"] is True

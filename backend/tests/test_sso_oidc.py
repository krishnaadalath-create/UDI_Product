"""OpenID Connect single sign-on against a configurable mock identity provider (tests/mock_idp.py), including each way a hostile provider or user might try to cheat."""
import re
import socket
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import text

from mock_idp import MockIdp
from test_api import PW, V1, ctx, login, make_user  # noqa: F401,F811
from test_security_hardening import app_with, hdr, raw_login, sql  # noqa: F401
from udi.platform import sso as ssomod


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture
def idp():
    i = MockIdp(free_port()).start()
    ssomod._JWKS.clear()
    yield i
    i.stop()


@pytest.fixture
def sso_ctx(ctx, idp):  # noqa: F811
    ctx.client = app_with(ctx, allow_private_destinations=True, allow_http_destinations=True)
    return ctx


def provider(ctx, idp, **over):  # noqa: F811
    admin = login(ctx)
    ctx.client.headers.update({})
    body = {"name": "Mock", "kind": "oidc", "issuer": idp.issuer, "client_id": idp.client_id, "client_secret": idp.client_secret, "allowed_domains": ["acme.com"], **over}
    r = ctx.client.post(f"{V1}/sso/providers", json=body, headers=admin)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert ctx.client.patch(f"{V1}/sso/providers/{pid}", json={"enabled": True}, headers=admin).status_code == 200
    return pid, admin


def browser_signin(ctx, idp, pid, return_to="/flows", tamper_state=None):  # noqa: F811
    """Plays the browser: start -> IdP authorize (real HTTP) -> callback. Returns the callback response."""
    c = ctx.client
    r = c.get(f"{V1}/auth/sso/{pid}/start", params={"return_to": return_to}, follow_redirects=False)
    assert r.status_code == 303, r.text
    loc = r.headers["location"]
    assert loc.startswith(idp.issuer + "/authorize")
    a = httpx.get(loc, follow_redirects=False)
    assert a.status_code == 302, a.text
    cb = urlsplit(a.headers["location"])
    q = parse_qs(cb.query)
    if tamper_state:
        q["state"] = [tamper_state]
    return c.get(cb.path, params={k: v[0] for k, v in q.items()}, follow_redirects=False)


def finish(ctx, r):  # noqa: F811
    assert r.status_code == 303 and r.headers["location"].startswith("/login/sso?code="), r.headers.get("location")
    code = r.headers["location"].split("code=")[1]
    return ctx.client.post(f"{V1}/auth/sso/exchange", json={"code": code})


def err_of(r):
    assert r.status_code == 303, r.status_code
    loc = r.headers["location"]
    assert loc.startswith("/login?sso_error="), loc
    return loc.split("=")[1]


def seed_dana(ctx):  # noqa: F811
    admin = login(ctx)
    make_user(ctx, admin, "dana@acme.com", "Designer")


# ------------------------------------------------------------------ the happy path
def test_signing_in_links_an_existing_user_and_the_token_never_travels_in_a_url(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    r = browser_signin(ctx, idp, pid)
    assert "token" not in r.headers["location"] and "eyJ" not in r.headers["location"]  # only an opaque one-time code
    t = finish(ctx, r)
    assert t.status_code == 200 and t.json()["return_to"] == "/flows"
    me = ctx.client.get(f"{V1}/me", headers=hdr(t)).json()
    assert me["email"] == "dana@acme.com"
    s = ctx.client.get(f"{V1}/auth/sessions", headers=hdr(t)).json()["items"]
    assert s[0]["method"] == "oidc"
    assert idp.token_calls and idp.token_calls[0]["basic"] and idp.token_calls[0]["has_secret"]  # client authenticated; PKCE verified by the IdP (it would have refused)
    assert sql(ctx, "select count(*) from user_identities where subject='idp-user-1'").scalar() == 1
    acts = [a["action"] for a in ctx.client.get(f"{V1}/audit?limit=20", headers=login(ctx)).json()["items"]]
    assert "auth.sso_login" in acts


def test_the_second_sign_in_follows_the_subject_not_the_email(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    assert finish(ctx, browser_signin(ctx, idp, pid)).status_code == 200
    idp.claims["email"] = "someone.else@acme.com"  # the provider now reports a different address for the same person: still dana
    t = finish(ctx, browser_signin(ctx, idp, pid))
    assert ctx.client.get(f"{V1}/me", headers=hdr(t)).json()["email"] == "dana@acme.com"
    idp.claims["sub"] = "a-different-person"  # a different person who now holds dana's old address must NOT take over her already-linked account
    idp.claims["email"] = "dana@acme.com"
    assert err_of(browser_signin(ctx, idp, pid)) == "identity_conflict"


def test_a_flow_return_to_is_only_ever_a_local_path(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    for evil in ("https://evil.example/x", "//evil.example", "/\\evil.example", "javascript:alert(1)"):
        assert finish(ctx, browser_signin(ctx, idp, pid, return_to=evil)).json()["return_to"] == "/"


# ------------------------------------------------------------------ the sign-in itself cannot be forged, replayed or redirected
def test_state_is_single_use_and_bound_to_the_browser_that_started_it(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    c = ctx.client
    r = c.get(f"{V1}/auth/sso/{pid}/start", follow_redirects=False)
    a = httpx.get(r.headers["location"], follow_redirects=False)
    cb = urlsplit(a.headers["location"])
    # (1) a DIFFERENT browser (no cookie) finishing someone else's sign-in: refused
    other = app_with(ctx, allow_private_destinations=True, allow_http_destinations=True)
    assert err_of(other.get(cb.path, params=parse_qs(cb.query) and {k: v[0] for k, v in parse_qs(cb.query).items()}, follow_redirects=False)) == "state_invalid"
    # the refused attempt spent the state: even the right browser cannot use it now
    assert err_of(c.get(cb.path, params={k: v[0] for k, v in parse_qs(cb.query).items()}, follow_redirects=False)) == "state_invalid"


def test_a_callback_can_only_be_used_once(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    c = ctx.client
    r = c.get(f"{V1}/auth/sso/{pid}/start", follow_redirects=False)
    cb = urlsplit(httpx.get(r.headers["location"], follow_redirects=False).headers["location"])
    params = {k: v[0] for k, v in parse_qs(cb.query).items()}
    first = c.get(cb.path, params=params, follow_redirects=False)
    assert first.status_code == 303 and first.headers["location"].startswith("/login/sso?code=")
    c.cookies.set("udi_sso", c.cookies.get("udi_sso") or "x", path="/api/v1/auth/sso")
    assert err_of(c.get(cb.path, params=params, follow_redirects=False)) == "state_invalid"  # replayed callback


@pytest.mark.parametrize("bad", ["", "x", "A" * 30, "../../etc/passwd"])
def test_forged_or_missing_state_is_refused(sso_ctx, idp, bad):
    ctx = sso_ctx
    seed_dana(ctx)
    provider(ctx, idp)
    assert err_of(ctx.client.get(f"{V1}/auth/sso/callback", params={"code": "c", "state": bad}, follow_redirects=False)) == "state_invalid"


def test_the_one_time_code_works_once_and_expires(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    r = browser_signin(ctx, idp, pid)
    code = r.headers["location"].split("code=")[1]
    assert ctx.client.post(f"{V1}/auth/sso/exchange", json={"code": code}).status_code == 200
    assert ctx.client.post(f"{V1}/auth/sso/exchange", json={"code": code}).status_code == 401  # spent
    assert ctx.client.post(f"{V1}/auth/sso/exchange", json={"code": "nonsense"}).status_code == 401
    r2 = browser_signin(ctx, idp, pid)
    sql(ctx, "update sso_exchanges set expires_at='2000-01-01'")
    assert ctx.client.post(f"{V1}/auth/sso/exchange", json={"code": r2.headers["location"].split("code=")[1]}).status_code == 401


def test_a_state_that_has_expired_is_refused(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    r = ctx.client.get(f"{V1}/auth/sso/{pid}/start", follow_redirects=False)
    cb = urlsplit(httpx.get(r.headers["location"], follow_redirects=False).headers["location"])
    sql(ctx, "update sso_transactions set expires_at='2000-01-01'")
    assert err_of(ctx.client.get(cb.path, params={k: v[0] for k, v in parse_qs(cb.query).items()}, follow_redirects=False)) == "state_invalid"


# ------------------------------------------------------------------ a hostile or broken identity provider
@pytest.mark.parametrize("mode", ["bad_nonce", "bad_aud", "bad_iss", "expired", "alg_none", "hs256_with_pubkey", "wrong_key", "multi_aud_no_azp", "no_sub"])
def test_a_tampered_id_token_is_refused(sso_ctx, idp, mode):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    idp.mode = mode
    assert err_of(browser_signin(ctx, idp, pid)) == "token_invalid"
    assert sql(ctx, "select count(*) from user_identities").scalar() == 0  # nothing was linked
    assert sql(ctx, "select count(*) from sso_exchanges").scalar() == 0


def test_a_discovery_document_for_a_different_issuer_is_refused(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, admin = provider(ctx, idp)
    idp.discovery_issuer = "http://evil.example"
    assert err_of(ctx.client.get(f"{V1}/auth/sso/{pid}/start", follow_redirects=False)) == "idp_error"
    t = ctx.client.post(f"{V1}/sso/providers/{pid}/test", headers=admin).json()
    assert t["ok"] is False and "idp_error" in t["message"]


def test_the_identity_provider_cannot_point_us_at_a_private_address_in_production_mode(ctx, idp):  # noqa: F811
    from udi.api.app import Settings, create_app  # default egress policy: private/loopback destinations refused
    from fastapi.testclient import TestClient
    c = TestClient(create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets, login_attempts_per_minute=500, inline_worker=True)), raise_server_exceptions=False)
    r = c.post(f"{V1}/sso/providers", json={"name": "X", "kind": "oidc", "issuer": idp.issuer, "client_id": "a"}, headers=login(ctx))
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_SSO"  # 127.0.0.1 is refused at configuration time (and again at use time)


def test_the_identity_provider_denying_access_is_reported_without_detail(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    c = ctx.client
    r = c.get(f"{V1}/auth/sso/{pid}/start", follow_redirects=False)
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    assert err_of(c.get(f"{V1}/auth/sso/callback", params={"error": "access_denied", "state": state}, follow_redirects=False)) == "idp_denied"


# ------------------------------------------------------------------ who may sign in
def test_unverified_email_and_foreign_domains_are_refused(sso_ctx, idp):
    ctx = sso_ctx
    seed_dana(ctx)
    pid, _ = provider(ctx, idp)
    idp.claims["email_verified"] = False
    assert err_of(browser_signin(ctx, idp, pid)) == "unverified_email"
    idp.claims.update(email_verified=True, email="dana@evil.example", sub="s2")
    assert err_of(browser_signin(ctx, idp, pid)) == "domain_not_allowed"
    idp.claims.pop("email")
    assert err_of(browser_signin(ctx, idp, pid)) == "no_email"


def test_no_matching_account_is_refused_unless_creation_is_on(sso_ctx, idp):
    ctx = sso_ctx
    pid, _ = provider(ctx, idp)
    idp.claims["email"] = "new.person@acme.com"
    assert err_of(browser_signin(ctx, idp, pid)) == "no_account"


def test_an_inactive_user_cannot_sign_in_through_sso(sso_ctx, idp):
    ctx = sso_ctx
    admin = login(ctx)
    uid, _ = make_user(ctx, admin, "dana@acme.com", "Designer")
    pid, _ = provider(ctx, idp)
    assert finish(ctx, browser_signin(ctx, idp, pid)).status_code == 200  # linked
    assert ctx.client.post(f"{V1}/users/{uid}/deactivate", headers=admin).status_code in (200, 204)
    assert err_of(browser_signin(ctx, idp, pid)) == "account_disabled"


def test_a_user_in_another_organisation_is_never_linked(sso_ctx, idp):
    ctx = sso_ctx
    sql(ctx, "insert into organizations (id, code, name) values ('org2','org2code','Other')")
    sql(ctx, "insert into users (id, org_id, email, display_name, password_hash, is_active, created_at, failed_logins) values ('u2','org2','carol@acme.com','C','', 1, current_timestamp, 0)")
    pid, _ = provider(ctx, idp)
    idp.claims["email"] = "carol@acme.com"
    assert err_of(browser_signin(ctx, idp, pid)) in ("no_account",)


# ------------------------------------------------------------------ automatic account creation
def test_automatic_creation_needs_domains_and_a_default_role_and_never_an_admin_role(sso_ctx, idp):
    ctx = sso_ctx
    admin = login(ctx)
    base = {"name": "J", "kind": "oidc", "issuer": idp.issuer, "client_id": "a", "jit_provisioning": True}
    r = ctx.client.post(f"{V1}/sso/providers", json=base, headers=admin)
    assert r.status_code == 422 and "domain" in r.json()["error"]["message"]
    r = ctx.client.post(f"{V1}/sso/providers", json={**base, "allowed_domains": ["acme.com"]}, headers=admin)
    assert r.status_code == 422 and "default role" in r.json()["error"]["message"]
    r = ctx.client.post(f"{V1}/sso/providers", json={**base, "allowed_domains": ["acme.com"], "default_role": "Administrator"}, headers=admin)
    assert r.status_code == 422 and "cannot be assigned automatically" in r.json()["error"]["message"]
    r = ctx.client.post(f"{V1}/sso/providers", json={**base, "allowed_domains": ["acme.com"], "default_role": "Designer", "group_role_map": {"g": "Administrator"}}, headers=admin)
    assert r.status_code == 422
    r = ctx.client.post(f"{V1}/sso/providers", json={**base, "allowed_domains": ["acme.com"], "default_role": "NoSuchRole"}, headers=admin)
    assert r.status_code == 422


def test_automatic_creation_creates_the_user_with_the_mapped_roles_and_no_password(sso_ctx, idp):
    ctx = sso_ctx
    pid, admin = provider(ctx, idp, jit_provisioning=True, default_role="Designer", group_claim="groups", group_role_map={"ops": "Operator"})
    idp.claims.update(email="new.person@acme.com", sub="s-new", groups=["ops", "other"])
    t = finish(ctx, browser_signin(ctx, idp, pid))
    assert t.status_code == 200
    me = ctx.client.get(f"{V1}/me", headers=hdr(t)).json()
    assert sorted(r["role"] for r in me["roles"]) == ["Designer", "Operator"]
    assert raw_login(ctx.client, "new.person@acme.com", "anything-at-all-123").status_code == 401  # there is no password to guess
    # a second person whose group claim says "Administrator" gets nothing extra
    idp.claims.update(email="p2@acme.com", sub="s-2", groups=["Administrator", "ops"])
    t2 = finish(ctx, browser_signin(ctx, idp, pid))
    assert sorted(r["role"] for r in ctx.client.get(f"{V1}/me", headers=hdr(t2)).json()["roles"]) == ["Designer", "Operator"]


# ------------------------------------------------------------------ enforcement and administration
def test_enforced_sso_refuses_password_login_except_for_break_glass_admins(sso_ctx, idp):
    ctx = sso_ctx
    admin = login(ctx)
    make_user(ctx, admin, "dana@acme.com", "Designer")
    pid, _ = provider(ctx, idp)
    assert raw_login(ctx.client, "dana@acme.com", PW + "!").status_code == 200
    assert ctx.client.patch(f"{V1}/sso/providers/{pid}", json={"enforce": True}, headers=admin).status_code == 200
    r = raw_login(ctx.client, "dana@acme.com", PW + "!")
    assert r.status_code == 403 and r.json()["error"]["code"] == "SSO_REQUIRED"
    assert raw_login(ctx.client, "dana@acme.com", "wrong-password-123").status_code == 401  # a wrong password still looks like any other failure
    assert raw_login(ctx.client, "admin@acme.com", PW).status_code == 200  # the administrator can still get in to repair a broken provider
    assert finish(ctx, browser_signin(ctx, idp, pid)).status_code == 200


def test_provider_administration_needs_sso_manage_and_never_returns_the_secret(sso_ctx, idp):
    ctx = sso_ctx
    admin = login(ctx)
    _, dana = make_user(ctx, admin, "dana@acme.com", "Designer")
    assert ctx.client.get(f"{V1}/sso/providers", headers=dana).status_code == 403
    assert ctx.client.post(f"{V1}/sso/providers", json={"name": "x", "kind": "oidc", "issuer": idp.issuer, "client_id": "a"}, headers=dana).status_code == 403
    pid, _ = provider(ctx, idp)
    body = ctx.client.get(f"{V1}/sso/providers", headers=admin).text
    assert idp.client_secret not in body and ctx.client.get(f"{V1}/audit?limit=50", headers=admin).text.count(idp.client_secret) == 0
    v = ctx.client.get(f"{V1}/sso/providers", headers=admin).json()["items"][0]
    assert v["has_client_secret"] is True and "client_secret" not in v and v["redirect_uri"].endswith("/api/v1/auth/sso/callback")
    pub = ctx.client.get(f"{V1}/auth/sso/providers").json()["items"]
    assert pub == [{"id": pid, "name": "Mock", "kind": "oidc"}]  # the public list reveals names only
    t = ctx.client.post(f"{V1}/sso/providers/{pid}/test", headers=admin).json()
    assert t["ok"] is True and t["pkce"] is True
    assert ctx.client.patch(f"{V1}/sso/providers/{pid}", json={"enabled": False}, headers=admin).status_code == 200
    assert ctx.client.get(f"{V1}/auth/sso/providers").json()["items"] == []  # disabled: not offered, and cannot be started
    assert ctx.client.get(f"{V1}/auth/sso/{pid}/start", follow_redirects=False).status_code == 404
    assert ctx.client.delete(f"{V1}/sso/providers/{pid}", headers=admin).status_code == 200
    assert pid not in [x["id"] for x in ctx.client.get(f"{V1}/sso/providers", headers=admin).json()["items"]]


def test_a_provider_cannot_be_edited_by_another_organisation(sso_ctx, idp):
    ctx = sso_ctx
    pid, admin = provider(ctx, idp)
    sql(ctx, "insert into organizations (id, code, name) values ('org2','org2code','Other')")
    sql(ctx, "update sso_providers set org_id='org2'")
    assert ctx.client.patch(f"{V1}/sso/providers/{pid}", json={"enabled": False}, headers=admin).status_code == 404
    assert ctx.client.delete(f"{V1}/sso/providers/{pid}", headers=admin).status_code == 404

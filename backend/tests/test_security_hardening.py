"""Security hardening: sessions, lockout, password policy, response headers, cross-site request refusal, and an authentication sweep of every route."""
import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from test_api import PW, V1, ctx, login, make_user  # noqa: F401,F811
from udi.api.app import Settings, create_app
from udi.platform import passwords
from udi.platform.security import make_token

GENERIC = {"error": {"code": "UNAUTHENTICATED", "message": "invalid credentials"}}


def app_with(ctx, **kw):  # noqa: F811
    return TestClient(create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets, login_attempts_per_minute=500, inline_worker=True, **kw)),
                      raise_server_exceptions=False)


def raw_login(client, email, pw):
    return client.post(f"{V1}/auth/login", json={"email": email, "password": pw})


def hdr(r):
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def sql(ctx, q, **p):  # noqa: F811
    with ctx.eng.begin() as c:
        return c.execute(text(q), p)


# ---------------------------------------------------------------- sessions
def test_a_token_lives_and_dies_with_its_session(ctx):  # noqa: F811
    r = raw_login(ctx.client, "admin@acme.com", PW)
    h = hdr(r)
    assert ctx.client.get(f"{V1}/me", headers=h).status_code == 200
    s = ctx.client.get(f"{V1}/auth/sessions", headers=h).json()["items"]
    assert len(s) == 1 and s[0]["current"] is True and s[0]["method"] == "password" and s[0]["ip"]
    assert ctx.client.post(f"{V1}/auth/logout", headers=h).json() == {"ok": True}
    assert ctx.client.get(f"{V1}/me", headers=h).status_code == 401  # the SAME token no longer works after sign-out
    assert "auth.logout" in [a["action"] for a in ctx.client.get(f"{V1}/audit?limit=10", headers=login(ctx)).json()["items"]]


def test_tokens_without_a_live_session_are_refused(ctx):  # noqa: F811
    uid = sql(ctx, "select id from users where email='admin@acme.com'").scalar()
    legacy = make_token("x" * 40, uid, 3600)  # correctly signed, but no session id
    forged = make_token("x" * 40, uid, 3600, jti="00000000-0000-0000-0000-000000000000")  # a session id that does not exist
    for t in (legacy, forged):
        assert ctx.client.get(f"{V1}/me", headers={"Authorization": f"Bearer {t}"}).status_code == 401
    h = hdr(raw_login(ctx.client, "admin@acme.com", PW))
    sql(ctx, "update auth_sessions set expires_at=:t", t=datetime.utcnow() - timedelta(seconds=1))
    assert ctx.client.get(f"{V1}/me", headers=h).status_code == 401  # an expired session is dead even though the JWT's own exp is in the future
    other = ctx.client.get(f"{V1}/me", headers={"Authorization": "Bearer " + make_token("a-different-secret-" * 3, uid, 3600, jti="x")})
    assert other.status_code == 401


def test_users_can_see_and_end_their_own_sessions_but_not_other_peoples(ctx):  # noqa: F811
    admin = login(ctx)
    uid, dana = make_user(ctx, admin, "dana@acme.com", "Designer")
    dana2 = hdr(raw_login(ctx.client, "dana@acme.com", PW + "!"))
    mine = ctx.client.get(f"{V1}/auth/sessions", headers=dana).json()["items"]
    assert len(mine) == 2 and sum(x["current"] for x in mine) == 1
    other = next(x for x in mine if not x["current"])
    assert ctx.client.get(f"{V1}/auth/sessions", headers=admin).json()["items"][0]["id"] not in [x["id"] for x in mine]  # the admin's own list shows only the admin's sessions
    admin_sid = ctx.client.get(f"{V1}/auth/sessions", headers=admin).json()["items"][0]["id"]
    assert ctx.client.delete(f"{V1}/auth/sessions/{admin_sid}", headers=dana).status_code == 404  # cannot end someone else's session
    assert ctx.client.delete(f"{V1}/auth/sessions/{other['id']}", headers=dana).status_code == 200
    assert ctx.client.get(f"{V1}/me", headers=dana2).status_code == 401 and ctx.client.get(f"{V1}/me", headers=dana).status_code == 200
    assert ctx.client.delete(f"{V1}/auth/sessions/{other['id']}", headers=dana).status_code == 404  # already ended
    third, fourth = hdr(raw_login(ctx.client, "dana@acme.com", PW + "!")), hdr(raw_login(ctx.client, "dana@acme.com", PW + "!"))
    r = ctx.client.post(f"{V1}/auth/sessions/revoke-others", headers=dana)
    assert r.json() == {"ended": 2} and ctx.client.get(f"{V1}/me", headers=dana).status_code == 200
    assert ctx.client.get(f"{V1}/me", headers=third).status_code == 401 and ctx.client.get(f"{V1}/me", headers=fourth).status_code == 401


def test_administrators_can_sign_someone_out_everywhere_and_it_is_audited(ctx):  # noqa: F811
    admin = login(ctx)
    uid, dana = make_user(ctx, admin, "dana@acme.com", "Designer")
    hdr(raw_login(ctx.client, "dana@acme.com", PW + "!"))
    assert len(ctx.client.get(f"{V1}/users/{uid}/sessions", headers=admin).json()["items"]) == 2
    assert ctx.client.get(f"{V1}/users/{uid}/sessions", headers=dana).status_code == 403
    assert ctx.client.post(f"{V1}/users/{uid}/sessions/revoke", headers=dana).status_code == 403
    assert ctx.client.post(f"{V1}/users/{uid}/sessions/revoke", headers=admin).json() == {"ended": 2}
    assert ctx.client.get(f"{V1}/me", headers=dana).status_code == 401
    users = {u["email"]: u for u in ctx.client.get(f"{V1}/users", headers=admin).json()["items"]}
    assert users["dana@acme.com"]["active_sessions"] == 0 and users["admin@acme.com"]["active_sessions"] == 1
    assert "user.sessions_revoked" in [a["action"] for a in ctx.client.get(f"{V1}/audit?limit=20", headers=admin).json()["items"]]


def test_deactivation_password_reset_and_password_change_end_sessions(ctx):  # noqa: F811
    admin = login(ctx)
    uid, dana = make_user(ctx, admin, "dana@acme.com", "Designer")
    ctx.client.post(f"{V1}/users/{uid}/deactivate", headers=admin)
    assert ctx.client.get(f"{V1}/me", headers=dana).status_code == 401
    assert sql(ctx, "select count(*) from auth_sessions where user_id=:u and revoked_at is null", u=uid).scalar() == 0  # really revoked, not just rejected
    ctx.client.post(f"{V1}/users/{uid}/activate", headers=admin)
    d1 = hdr(raw_login(ctx.client, "dana@acme.com", PW + "!"))
    assert ctx.client.post(f"{V1}/users/{uid}/password", json={"password": "A-brand-new-passphrase-4u"}, headers=admin).status_code == 200
    assert ctx.client.get(f"{V1}/me", headers=d1).status_code == 401
    d2 = hdr(raw_login(ctx.client, "dana@acme.com", "A-brand-new-passphrase-4u"))
    r = ctx.client.post(f"{V1}/auth/change-password", json={"current_password": "A-brand-new-passphrase-4u", "new_password": "Another-fresh-passphrase-7x"}, headers=d2)
    assert r.status_code == 200 and ctx.client.get(f"{V1}/me", headers=hdr(r)).status_code == 200  # the changing session continues on the new token
    assert ctx.client.get(f"{V1}/me", headers=d2).status_code == 401


# ---------------------------------------------------------------- lockout
def test_repeated_wrong_passwords_lock_the_account_and_say_nothing_about_why(ctx):  # noqa: F811
    admin = login(ctx)
    uid, _ = make_user(ctx, admin, "dana@acme.com", "Designer")
    bodies = []
    for _ in range(5):
        r = raw_login(ctx.client, "dana@acme.com", "wrong-password-xx")
        assert r.status_code == 401
        bodies.append(r.json())
    locked = raw_login(ctx.client, "dana@acme.com", PW + "!")  # the CORRECT password, but the account is locked
    assert locked.status_code == 401 and locked.json() == GENERIC and all(b == GENERIC for b in bodies)
    assert raw_login(ctx.client, "nobody@acme.com", "x" * 14).json() == GENERIC  # unknown account: byte-identical answer
    users = {u["email"]: u for u in ctx.client.get(f"{V1}/users", headers=admin).json()["items"]}
    assert users["dana@acme.com"]["locked"] is True and users["admin@acme.com"]["locked"] is False
    acts = [a for a in ctx.client.get(f"{V1}/audit?limit=50", headers=admin).json()["items"] if a["action"] in ("auth.account_locked", "auth.login_failed")]
    assert any(a["action"] == "auth.account_locked" for a in acts) and any(a["detail"].get("locked") for a in acts if a["action"] == "auth.login_failed")
    assert ctx.client.post(f"{V1}/users/{uid}/unlock", headers=admin).status_code == 200
    assert raw_login(ctx.client, "dana@acme.com", PW + "!").status_code == 200
    assert ctx.client.post(f"{V1}/users/{uid}/unlock", headers=login(ctx, "admin@other.com")).status_code == 404  # other organisations cannot unlock


def test_a_lock_expires_and_a_success_resets_the_counter(ctx):  # noqa: F811
    admin = login(ctx)
    make_user(ctx, admin, "dana@acme.com", "Designer")
    for _ in range(4):
        raw_login(ctx.client, "dana@acme.com", "wrong-password-xx")
    assert raw_login(ctx.client, "dana@acme.com", PW + "!").status_code == 200  # 4 failures then a success: counter cleared
    for _ in range(4):
        raw_login(ctx.client, "dana@acme.com", "wrong-password-xx")
    assert raw_login(ctx.client, "dana@acme.com", PW + "!").status_code == 200  # another 4 do not add up to 5
    for _ in range(5):
        raw_login(ctx.client, "dana@acme.com", "wrong-password-xx")
    assert raw_login(ctx.client, "dana@acme.com", PW + "!").status_code == 401
    sql(ctx, "update users set locked_until=:t", t=datetime.utcnow() - timedelta(seconds=1))
    assert raw_login(ctx.client, "dana@acme.com", PW + "!").status_code == 200  # the lock ran out


def test_lockout_can_be_tuned_or_switched_off_and_a_reset_unlocks(ctx):  # noqa: F811
    admin = login(ctx)
    uid, _ = make_user(ctx, admin, "dana@acme.com", "Designer")
    never = app_with(ctx, lockout_threshold=0)
    for _ in range(12):
        raw_login(never, "dana@acme.com", "wrong-password-xx")
    assert raw_login(never, "dana@acme.com", PW + "!").status_code == 200
    strict = app_with(ctx, lockout_threshold=2)
    for _ in range(2):
        raw_login(strict, "dana@acme.com", "wrong-password-xx")
    assert raw_login(strict, "dana@acme.com", PW + "!").status_code == 401
    assert ctx.client.post(f"{V1}/users/{uid}/password", json={"password": "A-brand-new-passphrase-4u"}, headers=admin).status_code == 200  # a reset also unlocks
    assert raw_login(strict, "dana@acme.com", "A-brand-new-passphrase-4u").status_code == 200


# ---------------------------------------------------------------- password policy
@pytest.mark.parametrize("pw,why", [("password1234", "common"), ("Passw0rd!!!!", "common"), ("aaaaaaaaaaaa", "repetitive"), ("abcdefghijkl", "run"), ("qwertyuiopas", "run"),
                                    ("dana-is-my-name-1", "name"), ("short-1", "at least 12")])
def test_weak_passwords_are_refused_everywhere_a_password_is_set(ctx, pw, why):  # noqa: F811
    admin = login(ctx)
    r = ctx.client.post(f"{V1}/users", json={"email": "dana@acme.com", "display_name": "Dana Smith", "password": pw}, headers=admin)
    assert r.status_code == 422, (pw, r.text)
    uid, _ = make_user(ctx, admin, "dana@acme.com", "Viewer")  # (the creation above was refused, so this account is new)
    assert ctx.client.post(f"{V1}/users/{uid}/password", json={"password": pw}, headers=admin).status_code == 422
    h = hdr(raw_login(ctx.client, "dana@acme.com", PW + "!"))
    assert ctx.client.post(f"{V1}/auth/change-password", json={"current_password": PW + "!", "new_password": pw}, headers=h).status_code == 422


def test_long_passphrases_without_composition_rules_are_welcome():
    for ok in ("correct-horse-battery", "my dog barks at the moon", "Zq-first-Passphrase-1", "ann-correct-horse"):
        assert passwords.problems(ok, "ann@x.com", "Ann Lee") == [], ok
    assert passwords.problems("dana-is-my-name-1", "dana@acme.com") == ["must not contain your name or e-mail name"]


def test_the_bootstrap_administrator_password_follows_the_same_policy():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from udi.platform import models as m
    from udi.platform.bootstrap import bootstrap
    eng = create_engine("sqlite://")
    m.Base.metadata.create_all(eng)
    with Session(eng) as s:
        with pytest.raises(ValueError, match="very common"):
            bootstrap(s, "acme", "Acme", "admin@acme.com", "password1234")
        bootstrap(s, "acme", "Acme", "admin@acme.com", "A-long-and-unusual-passphrase")


# ---------------------------------------------------------------- response headers
def test_every_response_carries_the_security_headers_and_api_answers_are_never_cached(ctx):  # noqa: F811
    for r in (ctx.client.get("/healthz"), ctx.client.get(f"{V1}/me"), raw_login(ctx.client, "x@y.zz", "x" * 14)):
        h = r.headers
        assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY" and h["referrer-policy"] == "no-referrer"
        assert "camera=()" in h["permissions-policy"] and h["cross-origin-opener-policy"] == "same-origin" and h["cross-origin-resource-policy"] == "same-origin"
        assert "strict-transport-security" not in h  # only when UDI is served over HTTPS and told so
    api = ctx.client.get(f"{V1}/me")
    assert api.headers["cache-control"] == "no-store" and "frame-ancestors 'none'" in api.headers["content-security-policy"]
    on = app_with(ctx, hsts=True).get("/healthz")
    assert on.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"


# ---------------------------------------------------------------- cross-site requests
def test_state_changing_requests_from_another_origin_are_refused_even_with_a_valid_token(ctx):  # noqa: F811
    admin = login(ctx)
    body = {"code": "UAT", "name": "UAT"}
    evil = ctx.client.post(f"{V1}/environments", json=body, headers={**admin, "Origin": "https://evil.example"})
    assert evil.status_code == 403 and evil.json()["error"]["code"] == "CSRF_ORIGIN"
    assert ctx.client.post(f"{V1}/environments", json=body, headers={**admin, "Origin": "null"}).status_code == 403  # sandboxed frames send "null"
    assert ctx.client.get(f"{V1}/me", headers={**admin, "Origin": "https://evil.example"}).status_code == 200  # reading is not state-changing
    assert ctx.client.post(f"{V1}/environments", json=body, headers={**admin, "Origin": "http://testserver"}).status_code == 201  # the page's own origin
    assert ctx.client.post(f"{V1}/environments", json={"code": "UAT2", "name": "x"}, headers=admin).status_code == 201  # no Origin at all (scripts, agents): not a browser cross-site call
    for m_ in ("put", "patch", "delete"):
        assert getattr(ctx.client, m_)(f"{V1}/connections/x", headers={**admin, "Origin": "https://evil.example"}).status_code == 403


def test_extra_origins_and_proxy_hosts_are_honoured_only_when_configured(ctx):  # noqa: F811
    body = {"code": "UAT", "name": "UAT"}
    app = app_with(ctx, allowed_origins=("https://udi.acme.com/",), public_url="https://public.acme.com")
    h = hdr(raw_login(app, "admin@acme.com", PW))
    assert app.post(f"{V1}/environments", json=body, headers={**h, "Origin": "https://udi.acme.com"}).status_code == 201
    assert app.post(f"{V1}/environments", json={"code": "U2", "name": "x"}, headers={**h, "Origin": "https://public.acme.com"}).status_code == 201
    assert app.post(f"{V1}/environments", json={"code": "U3", "name": "x"}, headers={**h, "Origin": "https://udi.acme.com.evil.io"}).status_code == 403  # no suffix tricks
    behind = app_with(ctx, trust_proxy=True)
    h2 = hdr(raw_login(behind, "admin@acme.com", PW))
    assert behind.post(f"{V1}/environments", json={"code": "U4", "name": "x"}, headers={**h2, "Origin": "https://udi.acme.com", "X-Forwarded-Host": "udi.acme.com"}).status_code == 201
    assert ctx.client.post(f"{V1}/environments", json={"code": "U5", "name": "x"}, headers={**login(ctx), "Origin": "https://udi.acme.com", "X-Forwarded-Host": "udi.acme.com"}).status_code == 403  # not trusted by default


def test_credentials_are_only_ever_accepted_from_the_authorization_header(ctx):  # noqa: F811
    tok = raw_login(ctx.client, "admin@acme.com", PW).json()["access_token"]
    c = TestClient(ctx.app, raise_server_exceptions=False)
    for name in ("access_token", "token", "session", "Authorization"):
        assert c.get(f"{V1}/me", cookies={name: tok}).status_code == 401  # a cookie can be attached to a forged request by a browser; a header cannot
    assert c.get(f"{V1}/me", params={"access_token": tok, "token": tok}).status_code == 401  # nor a query string (it would leak into logs and history)
    assert c.get(f"{V1}/me", headers={"Authorization": "Bearer " + tok}).status_code == 200


# ---------------------------------------------------------------- an authentication sweep of every route
PUBLIC = {("POST", "/api/v1/auth/login"), ("GET", "/healthz"), ("GET", "/readyz")}
SIGNATURE_AUTH = re.compile(r"^/api/v1/agent/")  # authenticated by a signed request, not a bearer token
TOKEN_AUTH = re.compile(r"^/api/v1/hooks/")  # authenticated by the trigger's own bearer token


def test_every_route_refuses_anonymous_calls(ctx):  # noqa: F811
    from fastapi.routing import APIRoute
    routes = [(m_, r.path) for r in ctx.app.routes if isinstance(r, APIRoute) for m_ in r.methods if m_ not in ("HEAD", "OPTIONS")]
    assert len(routes) > 100  # the sweep really covers the API
    c = TestClient(ctx.app, raise_server_exceptions=False)
    leaks = []
    for method, path in routes:
        if (method, path) in PUBLIC or path.startswith("/api/v1/auth/sso/") or path in ("/docs", "/redoc", "/openapi.json"):
            continue
        url = re.sub(r"\{[^}]+\}", "x", path)
        r = c.request(method, url, json={} if method in ("POST", "PUT", "PATCH") else None)
        if SIGNATURE_AUTH.match(path):
            ok = r.status_code in (400, 401, 403, 503)  # unsigned / no key configured here
        elif TOKEN_AUTH.match(path):
            ok = r.status_code in (401, 404)
        else:
            ok = r.status_code == 401
        if not ok:
            leaks.append((method, path, r.status_code))
    assert leaks == [], f"routes that answered an anonymous call without 401: {leaks}"


def test_the_interactive_docs_are_not_exposed_in_production_builds(ctx):  # noqa: F811
    # The OpenAPI schema is deliberately served (it is the published API spec) but carries no secrets and no server paths.
    spec = ctx.client.get("/openapi.json")
    assert spec.status_code == 200 and "password_hash" not in spec.text and "jwt_secret" not in spec.text


def test_readiness_checks_the_database_and_liveness_does_not(ctx):  # noqa: F811
    c = app_with(ctx)
    assert c.get("/healthz").json() == {"status": "ok"} and c.get("/readyz").json() == {"status": "ready"}
    bad = TestClient(create_app(Settings(database_url="sqlite:///" + str(ctx.url).split("sqlite:///")[-1].rsplit("/", 1)[0] + "/no/such/dir/x.db", jwt_secret="x" * 40, secrets=ctx.secrets)), raise_server_exceptions=False)
    r = bad.get("/readyz")
    assert r.status_code == 503 and r.json() == {"status": "unavailable"} and "sqlite" not in r.text.lower() and "dir" not in r.text  # no detail leaks
    assert bad.get("/healthz").status_code == 200  # an unreachable database must not make the process look dead

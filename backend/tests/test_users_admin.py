"""User and role administration through the real API."""
import time

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from test_api import PW, V1, ctx, login, make_user  # noqa: F401
from udi.platform import models as m


def uid_of(c, admin, email):
    return next(u["id"] for u in c.client.get(f"{V1}/users", headers=admin).json()["items"] if u["email"] == email)


def test_listing_and_role_catalogue_need_user_manage_and_show_scoped_assignments(ctx):
    admin = login(ctx)
    _, designer = make_user(ctx, admin, "dana@acme.com", "Designer")
    make_user(ctx, admin, "scoped@acme.com", "Operator", env="TEST")
    assert ctx.client.get(f"{V1}/users", headers=designer).status_code == 403
    assert ctx.client.get(f"{V1}/roles", headers=designer).status_code == 403
    users = {u["email"]: u for u in ctx.client.get(f"{V1}/users", headers=admin).json()["items"]}
    assert set(users) == {"admin@acme.com", "dana@acme.com", "scoped@acme.com"}  # not the other organisation's admin
    assert users["scoped@acme.com"]["roles"][0]["environment"] == "TEST" and users["admin@acme.com"]["me"] is True
    assert "password_hash" not in str(users)
    roles = ctx.client.get(f"{V1}/roles", headers=admin).json()
    by = {r["name"]: r["permissions"] for r in roles["items"]}
    assert {"Administrator", "Designer", "Operator", "Viewer", "Approver"} <= set(by) and "approval.decide" in by["Approver"] and roles["editable"] is False
    assert all(p["description"] for p in roles["permissions"])


def test_assign_and_revoke_roles_with_scope_and_audit(ctx):
    admin = login(ctx)
    uid, _ = make_user(ctx, admin, "dana@acme.com", "Viewer")
    r = ctx.client.post(f"{V1}/users/{uid}/roles", json={"role": "Operator", "environment": "DEV"}, headers=admin)
    assert r.status_code == 201 and r.json()["assignment_id"]
    assert ctx.client.post(f"{V1}/users/{uid}/roles", json={"role": "Operator", "environment": "DEV"}, headers=admin).status_code == 409
    assert ctx.client.post(f"{V1}/users/{uid}/roles", json={"role": "Viewer", "environment": None}, headers=admin).status_code == 409  # global duplicate (NULL scope)
    assert ctx.client.post(f"{V1}/users/{uid}/roles", json={"role": "Nope"}, headers=admin).status_code == 404
    roles = next(u for u in ctx.client.get(f"{V1}/users", headers=admin).json()["items"] if u["id"] == uid)["roles"]
    assert {(x["role"], x["environment"]) for x in roles} == {("Viewer", None), ("Operator", "DEV")}
    h = login(ctx, "dana@acme.com", PW + "!")
    assert any(p["permission"] == "flow.execute" and p["environment"] == "DEV" for p in ctx.client.get(f"{V1}/me", headers=h).json()["permissions"])
    aid = r.json()["assignment_id"]
    assert ctx.client.delete(f"{V1}/users/{uid}/roles/{aid}", headers=admin).status_code == 200
    assert not any(p["permission"] == "flow.execute" for p in ctx.client.get(f"{V1}/me", headers=h).json()["permissions"])  # effective immediately, same token
    assert ctx.client.delete(f"{V1}/users/{uid}/roles/{aid}", headers=admin).status_code == 404
    acts = [a["action"] for a in ctx.client.get(f"{V1}/audit", headers=admin).json()["items"]]
    assert "user.role_assign" in acts and "user.role_revoke" in acts


def test_cannot_revoke_or_deactivate_the_last_administrator(ctx):
    admin = login(ctx)
    me = uid_of(ctx, admin, "admin@acme.com")
    aid = next(x["assignment_id"] for x in ctx.client.get(f"{V1}/users", headers=admin).json()["items"][0]["roles"] if x["role"] == "Administrator")
    r = ctx.client.delete(f"{V1}/users/{me}/roles/{aid}", headers=admin)
    assert r.status_code == 409 and r.json()["error"]["code"] == "LAST_ADMIN"
    assert ctx.client.post(f"{V1}/users/{me}/deactivate", headers=admin).json()["error"]["code"] == "LAST_ADMIN"
    # a scoped administrator does not count as a manager of the whole organisation
    uid, _ = make_user(ctx, admin, "scopedadmin@acme.com", "Administrator", env="DEV")
    assert ctx.client.post(f"{V1}/users/{me}/deactivate", headers=admin).status_code == 409
    uid2, h2 = make_user(ctx, admin, "second@acme.com", "Administrator")
    assert ctx.client.post(f"{V1}/users/{me}/deactivate", headers=admin).status_code == 200  # now there is another one
    assert ctx.client.post(f"{V1}/users/{uid2}/deactivate", headers=h2).status_code == 409  # and now THAT one is the last
    assert ctx.client.post(f"{V1}/users/{me}/activate", headers=h2).status_code == 200


def test_deactivate_ends_sessions_immediately_and_activate_restores_sign_in(ctx):
    admin = login(ctx)
    uid, h = make_user(ctx, admin, "dana@acme.com", "Designer")
    assert ctx.client.get(f"{V1}/me", headers=h).status_code == 200
    ctx.client.post(f"{V1}/users/{uid}/deactivate", headers=admin)
    assert ctx.client.get(f"{V1}/me", headers=h).status_code == 401
    assert ctx.client.post(f"{V1}/auth/login", json={"email": "dana@acme.com", "password": PW + "!"}).status_code == 401
    ctx.client.post(f"{V1}/users/{uid}/activate", headers=admin)
    assert ctx.client.post(f"{V1}/auth/login", json={"email": "dana@acme.com", "password": PW + "!"}).status_code == 200


def test_admin_password_reset_ends_old_sessions_and_never_records_the_password(ctx):
    admin = login(ctx)
    uid, old = make_user(ctx, admin, "dana@acme.com", "Designer")
    time.sleep(1.1)  # session tokens carry whole-second issue times
    new_pw = "Brand-new passphrase 42"
    assert ctx.client.post(f"{V1}/users/{uid}/password", json={"password": "short"}, headers=admin).status_code == 422
    assert ctx.client.post(f"{V1}/users/{uid}/password", json={"password": "dana@acme.com!!!!"}, headers=admin).json()["error"]["code"] == "WEAK_PASSWORD"
    assert ctx.client.post(f"{V1}/users/{uid}/password", json={"password": "aaaaaaaaaaaaaaaa"}, headers=admin).status_code == 422
    assert ctx.client.post(f"{V1}/users/{uid}/password", json={"password": new_pw}, headers=old).status_code == 403  # a Designer cannot reset passwords
    assert ctx.client.post(f"{V1}/users/{uid}/password", json={"password": new_pw}, headers=admin).status_code == 200
    assert ctx.client.get(f"{V1}/me", headers=old).status_code == 401  # the old session is over
    assert ctx.client.post(f"{V1}/auth/login", json={"email": "dana@acme.com", "password": PW + "!"}).status_code == 401
    assert ctx.client.post(f"{V1}/auth/login", json={"email": "dana@acme.com", "password": new_pw}).status_code == 200
    with Session(ctx.eng) as s:
        dump = str(s.execute(text("select detail from audit_events")).all()) + str(s.execute(text("select password_hash from users")).all())
    assert new_pw not in dump and "user.password_reset" in str(ctx.client.get(f"{V1}/audit", headers=admin).json())


def test_change_own_password_requires_the_current_one_and_keeps_the_user_signed_in(ctx):
    admin = login(ctx)
    _, h = make_user(ctx, admin, "dana@acme.com", "Designer")
    time.sleep(1.1)
    bad = ctx.client.post(f"{V1}/auth/change-password", json={"current_password": "wrong-password-1", "new_password": "A totally new secret 77"}, headers=h)
    assert bad.status_code == 403 and bad.json()["error"]["code"] == "WRONG_PASSWORD"
    assert ctx.client.post(f"{V1}/auth/change-password", json={"current_password": PW + "!", "new_password": PW + "!"}, headers=h).status_code == 422
    ok = ctx.client.post(f"{V1}/auth/change-password", json={"current_password": PW + "!", "new_password": "A totally new secret 77"}, headers=h)
    assert ok.status_code == 200
    fresh = {"Authorization": "Bearer " + ok.json()["access_token"]}
    assert ctx.client.get(f"{V1}/me", headers=fresh).status_code == 200  # the returned token works
    assert ctx.client.get(f"{V1}/me", headers=h).status_code == 401  # the old one does not
    assert ctx.client.post(f"{V1}/auth/login", json={"email": "dana@acme.com", "password": "A totally new secret 77"}).status_code == 200


def test_other_organisations_cannot_be_touched_and_names_can_be_edited(ctx):
    admin = login(ctx)
    other = login(ctx, "admin@other.com")
    victim = uid_of(ctx, other, "admin@other.com")
    for call in (lambda: ctx.client.post(f"{V1}/users/{victim}/deactivate", headers=admin),
                 lambda: ctx.client.post(f"{V1}/users/{victim}/password", json={"password": "Another long passphrase 9"}, headers=admin),
                 lambda: ctx.client.patch(f"{V1}/users/{victim}", json={"display_name": "x"}, headers=admin),
                 lambda: ctx.client.post(f"{V1}/users/{victim}/roles", json={"role": "Viewer"}, headers=admin)):
        assert call().status_code == 404
    uid, _ = make_user(ctx, admin, "dana@acme.com", "Viewer")
    assert ctx.client.patch(f"{V1}/users/{uid}", json={"display_name": "  Dana D  "}, headers=admin).status_code == 200
    assert next(u for u in ctx.client.get(f"{V1}/users", headers=admin).json()["items"] if u["id"] == uid)["display_name"] == "Dana D"
    assert ctx.client.post(f"{V1}/auth/login", json={"email": "admin@other.com", "password": PW}).status_code == 200  # untouched

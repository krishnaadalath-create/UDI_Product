"""Deployment approval workflow, through the real API."""
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from test_api import V1, ctx, login, make_user, setup_flow  # noqa: F401  (ctx is a fixture)
from udi.platform import approvals as appr
from udi.platform import models as m


def deploy(c, h, env, version=1):
    return c.client.post(f"{V1}/flows/emp/versions/{version}/deployments", json={"environment": env}, headers=h)


def ask(c, h, env, version=1, reason="needed for the month-end load"):
    return c.client.post(f"{V1}/approvals", json={"flow": "emp", "version": version, "environment": env, "reason": reason}, headers=h)


def policy(c, h, env, n=1, ttl=72):
    r = c.client.put(f"{V1}/approval-policies/{env}", json={"required_approvals": n, "ttl_hours": ttl}, headers=h)
    assert r.status_code == 200, r.text


@pytest.fixture
def w(ctx):  # noqa: F811
    admin = login(ctx)
    setup_flow(ctx, admin)
    ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)
    for e in ("DEV", "TEST"):
        assert deploy(ctx, admin, e).status_code == 201
    _, dev = make_user(ctx, admin, "dana@acme.com", "Designer")
    _, ap1 = make_user(ctx, admin, "al@acme.com", "Approver")
    _, ap2 = make_user(ctx, admin, "bo@acme.com", "Approver")
    ctx.admin, ctx.designer, ctx.ap1, ctx.ap2 = admin, dev, ap1, ap2
    return ctx


def test_without_a_policy_deploys_are_unchanged_and_requests_are_refused(w):
    r = ask(w, w.designer, "PROD")
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_APPROVAL_NEEDED"
    assert deploy(w, w.designer, "PROD").status_code == 201


def test_full_cycle_request_approve_deploy_and_the_approval_is_single_use(w):
    policy(w, w.admin, "PROD")
    d = deploy(w, w.designer, "PROD")
    assert d.status_code == 409 and d.json()["error"]["code"] == "APPROVAL_REQUIRED"
    r = ask(w, w.designer, "PROD")
    assert r.status_code == 201
    req = r.json()
    assert req["status"] == "PENDING" and req["required_approvals"] == 1 and req["mine"] and not req["can_decide"]
    assert req["diff"]["baseline"] is False and req["diff"]["added"] == ["m", "s", "t"]
    assert deploy(w, w.designer, "PROD").status_code == 409  # still pending
    ok = w.client.post(f"{V1}/approvals/{req['id']}/approve", json={"comment": "looks right"}, headers=w.ap1)
    assert ok.status_code == 200 and ok.json()["status"] == "APPROVED"
    assert deploy(w, w.designer, "PROD").status_code == 201
    again = deploy(w, w.designer, "PROD")
    assert again.status_code == 409  # consumed (or already deployed): never a second deployment from one approval
    got = w.client.get(f"{V1}/approvals/{req['id']}", headers=w.admin).json()
    assert got["status"] == "CONSUMED" and got["decisions"][0]["by"] == "al@acme.com"
    acts = [a["action"] for a in w.client.get(f"{V1}/audit", headers=w.admin).json()["items"]]
    assert {"approval.policy_set", "approval.request", "approval.approve", "flow.deploy"} <= set(acts)
    dep = [a for a in w.client.get(f"{V1}/audit", headers=w.admin).json()["items"] if a["action"] == "flow.deploy" and a["environment"] == "PROD"][0]
    assert dep["detail"]["approval_request"] == req["id"]


def test_requester_can_never_approve_their_own_request_even_as_administrator(w):
    policy(w, w.admin, "PROD")
    req = ask(w, w.admin, "PROD").json()  # the administrator holds both flow.deploy and approval.decide
    r = w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.admin)
    assert r.status_code == 403 and r.json()["error"]["code"] == "SELF_APPROVAL"
    assert deploy(w, w.admin, "PROD").status_code == 409
    assert w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.ap1).json()["status"] == "APPROVED"
    assert deploy(w, w.admin, "PROD").status_code == 201


def test_two_distinct_approvers_are_required_and_one_cannot_vote_twice(w):
    policy(w, w.admin, "PROD", n=2)
    req = ask(w, w.designer, "PROD").json()
    a = w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.ap1).json()
    assert a["status"] == "PENDING" and a["approvals"] == 1 and not a["can_decide"]
    dup = w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.ap1)
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "ALREADY_DECIDED"
    assert deploy(w, w.designer, "PROD").status_code == 409
    assert w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.ap2).json()["status"] == "APPROVED"
    assert deploy(w, w.designer, "PROD").status_code == 201


def test_a_rejection_ends_it_needs_a_reason_and_blocks_deploy(w):
    policy(w, w.admin, "PROD", n=2)
    req = ask(w, w.designer, "PROD").json()
    assert w.client.post(f"{V1}/approvals/{req['id']}/reject", json={}, headers=w.ap1).status_code == 422
    r = w.client.post(f"{V1}/approvals/{req['id']}/reject", json={"comment": "wrong mapping"}, headers=w.ap1).json()
    assert r["status"] == "REJECTED" and r["decisions"][0]["comment"] == "wrong mapping"
    late = w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.ap2)
    assert late.status_code == 409 and late.json()["error"]["code"] == "NOT_PENDING"
    assert deploy(w, w.designer, "PROD").status_code == 409
    assert ask(w, w.designer, "PROD").status_code == 201  # a fresh request is allowed after a rejection


def test_only_one_open_request_per_version_and_environment_and_cancel(w):
    policy(w, w.admin, "PROD")
    first = ask(w, w.designer, "PROD").json()
    dup = ask(w, w.designer, "PROD")
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "REQUEST_EXISTS"
    stranger = w.client.post(f"{V1}/approvals/{first['id']}/cancel", headers=w.ap1)
    assert stranger.status_code == 403
    assert w.client.post(f"{V1}/approvals/{first['id']}/cancel", headers=w.designer).json()["status"] == "CANCELLED"
    assert w.client.post(f"{V1}/approvals/{first['id']}/cancel", headers=w.designer).status_code == 409
    assert ask(w, w.designer, "PROD").status_code == 201


def test_requests_expire_and_an_expired_approval_cannot_be_used(w):
    policy(w, w.admin, "PROD")
    req = ask(w, w.designer, "PROD").json()
    w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.ap1)
    with Session(w.eng) as s:
        r = s.get(m.ApprovalRequest, req["id"])
        r.expires_at = appr.now() - timedelta(minutes=1)
        s.commit()
    d = deploy(w, w.designer, "PROD")
    assert d.status_code == 409 and d.json()["error"]["code"] == "APPROVAL_REQUIRED"
    assert w.client.get(f"{V1}/approvals/{req['id']}", headers=w.admin).json()["status"] == "EXPIRED"
    assert ask(w, w.designer, "PROD").status_code == 201  # the live-request slot was released


def test_approver_scope_and_policy_permissions(w):
    policy(w, w.admin, "PROD")
    _, test_only = make_user(w, w.admin, "tess@acme.com", "Approver", env="TEST")
    req = ask(w, w.designer, "PROD").json()
    r = w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=test_only)
    assert r.status_code == 403  # approval.decide only in TEST, request is for PROD
    assert w.client.get(f"{V1}/approvals/{req['id']}", headers=test_only).json()["can_decide"] is False
    assert w.client.put(f"{V1}/approval-policies/PROD", json={"required_approvals": 1, "ttl_hours": 1}, headers=w.designer).status_code == 403
    assert w.client.delete(f"{V1}/approval-policies/PROD", headers=w.ap1).status_code == 403
    _, viewer = make_user(w, w.admin, "vi@acme.com", "Viewer")
    assert ask(w, viewer, "PROD").status_code == 403  # no flow.deploy
    items = w.client.get(f"{V1}/approval-policies", headers=viewer).json()["items"]
    assert {i["environment"]: i["enabled"] for i in items}["PROD"] is True


def test_other_organisations_cannot_see_or_decide(w):
    policy(w, w.admin, "PROD")
    req = ask(w, w.designer, "PROD").json()
    other = login(w, "admin@other.com")
    assert w.client.get(f"{V1}/approvals/{req['id']}", headers=other).status_code == 404
    assert w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=other).status_code == 404
    assert w.client.get(f"{V1}/approvals", headers=other).json()["items"] == []


def test_a_new_version_needs_its_own_approval_and_promotion_order_still_applies(w):
    policy(w, w.admin, "TEST")
    # v2 published, deployed to DEV only
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": w.client.get(f"{V1}/flows/emp/versions", headers=w.admin).json()["items"][0]["definition"]}, headers=w.admin)
    w.client.post(f"{V1}/flows/emp/publish", headers=w.admin)
    assert ask(w, w.designer, "TEST", version=2).json()["error"]["code"] == "PROMOTION_ORDER"
    assert deploy(w, w.designer, "DEV", version=2).status_code == 201
    req = ask(w, w.designer, "TEST", version=2)
    assert req.status_code == 201 and req.json()["deployed_version"] == 1
    assert req.json()["diff"] == {"added": [], "removed": [], "changed": [], "baseline": True}
    w.client.post(f"{V1}/approvals/{req.json()['id']}/approve", json={}, headers=w.ap1)
    assert deploy(w, w.designer, "TEST", version=1).status_code == 409  # approval was for v2, and v1 is already there
    assert deploy(w, w.designer, "TEST", version=2).status_code == 201


def test_removing_a_policy_restores_direct_deploys_and_changes_are_audited(w):
    policy(w, w.admin, "PROD")
    assert deploy(w, w.designer, "PROD").status_code == 409
    assert w.client.delete(f"{V1}/approval-policies/PROD", headers=w.admin).status_code == 200
    assert deploy(w, w.designer, "PROD").status_code == 201
    acts = [a["action"] for a in w.client.get(f"{V1}/audit", headers=w.admin).json()["items"]]
    assert "approval.policy_removed" in acts
    assert w.client.put(f"{V1}/approval-policies/PROD", json={"required_approvals": 9, "ttl_hours": 1}, headers=w.admin).status_code == 422
    assert w.client.put(f"{V1}/approval-policies/NOPE", json={"required_approvals": 1, "ttl_hours": 1}, headers=w.admin).status_code == 404


def test_notifications_are_recorded_for_requests_and_decisions(w):
    with Session(w.eng) as s:
        org = s.scalar(select(m.Organization).where(m.Organization.code == "acme"))
        uid = s.scalar(select(m.User.id).where(m.User.email == "admin@acme.com"))
        s.add(m.NotificationConfig(org_id=org.id, name="hook", kind="webhook", settings={}, events=["approval.requested", "approval.decided"],
                                   created_by=uid))
        s.commit()
    policy(w, w.admin, "PROD")
    req = ask(w, w.designer, "PROD").json()
    w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.ap1)
    with Session(w.eng) as s:
        rows = s.scalars(select(m.NotificationHistory).order_by(m.NotificationHistory.created_at)).all()
    assert [r.event for r in rows] == ["approval.requested", "approval.decided"]
    assert "emp v1" in rows[0].payload["title"] and rows[1].payload["facts"][-1] == ["Approvals", "1/1"]


def test_deploy_cannot_be_authorised_by_a_forged_checksum_or_a_tampered_version(w):
    policy(w, w.admin, "PROD")
    req = ask(w, w.designer, "PROD").json()
    w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.ap1)
    with Session(w.eng) as s:  # simulate someone altering the stored version after approval
        v = s.scalar(select(m.FlowVersion).where(m.FlowVersion.version == 1))
        s.execute(text("update flow_versions set checksum='deadbeef' where id=:i"), {"i": v.id})
        s.commit()
    d = deploy(w, w.designer, "PROD")
    assert d.status_code == 409 and d.json()["error"]["code"] == "VERSION_CHANGED"


def test_concurrent_deploys_with_one_approval_deploy_at_most_once(w):
    from concurrent.futures import ThreadPoolExecutor
    policy(w, w.admin, "PROD")
    req = ask(w, w.designer, "PROD").json()
    w.client.post(f"{V1}/approvals/{req['id']}/approve", json={}, headers=w.ap1)
    with ThreadPoolExecutor(6) as ex:
        codes = [f.result().status_code for f in [ex.submit(deploy, w, w.designer, "PROD") for _ in range(6)]]
    assert codes.count(201) == 1, codes
    with Session(w.eng) as s:
        assert s.scalar(text("select count(*) from flow_deployments fd join environments e on e.id=fd.environment_id where e.code='PROD'")) == 1

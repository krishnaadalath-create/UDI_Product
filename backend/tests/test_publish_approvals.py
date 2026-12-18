"""Approval workflow for PUBLISHING a draft, through the real API."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from test_api import FLOW, V1, ctx, login, make_user, setup_flow  # noqa: F401  (ctx is a fixture)


def publish(c, h):
    return c.client.post(f"{V1}/flows/emp/publish", headers=h)


def ask(c, h, reason="release for month end", **kw):
    return c.client.post(f"{V1}/approvals", json={"flow": "emp", "action": "publish", "reason": reason, **kw}, headers=h)


def policy(c, h, n=1, ttl=72):
    r = c.client.put(f"{V1}/approval-policies/publish", json={"required_approvals": n, "ttl_hours": ttl}, headers=h)
    assert r.status_code == 200, r.text


def decide(c, h, rid, what="approve", comment="ok"):
    return c.client.post(f"{V1}/approvals/{rid}/{what}", json={"comment": comment}, headers=h)


def code(r):
    return r.json().get("error", {}).get("code")


def edited():
    d = copy.deepcopy(FLOW)
    d["nodes"][1]["config"]["mappings"][1]["expr"] = "lower(name)"
    return d


@pytest.fixture
def w(ctx):  # noqa: F811
    admin = login(ctx)
    setup_flow(ctx, admin)  # creates draft v1 of 'emp'; nothing is published yet
    _, des = make_user(ctx, admin, "dana@acme.com", "Designer")
    _, ap1 = make_user(ctx, admin, "al@acme.com", "Approver")
    _, ap2 = make_user(ctx, admin, "bo@acme.com", "Approver")
    _, prod_ap = make_user(ctx, admin, "pia@acme.com", "Approver", env="PROD")  # an approver for PROD deployments only
    _, viewer = make_user(ctx, admin, "vic@acme.com", "Viewer")
    ctx.admin, ctx.des, ctx.ap1, ctx.ap2, ctx.prod_ap, ctx.viewer = admin, des, ap1, ap2, prod_ap, viewer
    return ctx


def test_without_a_policy_publishing_is_unchanged_and_requests_are_refused(w):
    r = ask(w, w.des)
    assert r.status_code == 409 and code(r) == "NO_APPROVAL_NEEDED"
    assert publish(w, w.des).status_code == 200


def test_full_cycle_request_approve_publish_and_the_approval_is_single_use(w):
    policy(w, w.admin)
    p = publish(w, w.des)
    assert p.status_code == 409 and code(p) == "APPROVAL_REQUIRED"
    r = ask(w, w.des)
    assert r.status_code == 201
    req = r.json()
    assert req["action"] == "publish" and req["environment"] is None and req["status"] == "PENDING" and req["version"] == 1 and req["mine"]
    assert req["diff"]["baseline"] is False and req["diff"]["added"] == ["m", "s", "t"] and req["draft"]["still_matches"] is True
    assert req["can_decide"] is False  # never your own
    assert code(decide(w, w.des, req["id"])) == "FORBIDDEN"  # a Designer holds no approval.decide at all
    assert publish(w, w.des).status_code == 409  # still pending
    ok = decide(w, w.ap1, req["id"], comment="looks right")
    assert ok.status_code == 200 and ok.json()["status"] == "APPROVED"
    pub = publish(w, w.des)
    assert pub.status_code == 200 and pub.json()["status"] == "PUBLISHED"
    got = w.client.get(f"{V1}/approvals/{req['id']}", headers=w.admin).json()
    assert got["status"] == "CONSUMED"
    audit = w.client.get(f"{V1}/audit?action=flow.publish", headers=w.admin).json()["items"]
    assert audit[0]["detail"]["approval_request"] == req["id"]  # the publish event names the approval that authorised it
    # one approval, one publish: the next draft needs its own
    assert w.client.put(f"{V1}/flows/emp/draft", json={"definition": edited()}, headers=w.des).json()["version"] == 2
    again = publish(w, w.des)
    assert again.status_code == 409 and code(again) == "APPROVAL_REQUIRED"
    r2 = ask(w, w.des).json()
    assert r2["diff"]["baseline"] is True and r2["diff"]["changed"] == ["m"] and r2["deployed_version"] == 1  # compared with the last published version


def test_n_distinct_approvers_and_any_rejection_ends_it(w):
    policy(w, w.admin, n=2)
    rid = ask(w, w.des).json()["id"]
    assert decide(w, w.ap1, rid).json()["status"] == "PENDING"
    assert code(decide(w, w.ap1, rid)) == "ALREADY_DECIDED"  # the same person cannot count twice
    assert publish(w, w.des).status_code == 409
    assert decide(w, w.ap2, rid).json()["status"] == "APPROVED"
    assert publish(w, w.des).status_code == 200
    # rejection path on the next draft
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": edited()}, headers=w.des)
    rid = ask(w, w.des).json()["id"]
    assert code(decide(w, w.ap1, rid, "reject", comment="  ")) == "COMMENT_REQUIRED"
    rej = decide(w, w.ap1, rid, "reject", comment="wrong mapping")
    assert rej.json()["status"] == "REJECTED"
    assert code(decide(w, w.ap2, rid)) == "NOT_PENDING"
    assert code(publish(w, w.des)) == "APPROVAL_REQUIRED"
    assert ask(w, w.des).status_code == 201  # a rejected request frees the slot for a new one


def test_editing_the_draft_voids_the_open_request_but_an_identical_save_does_not(w):
    policy(w, w.admin)
    rid = ask(w, w.des).json()["id"]
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": FLOW}, headers=w.des)  # byte-identical content
    assert w.client.get(f"{V1}/approvals/{rid}", headers=w.admin).json()["status"] == "PENDING"
    assert decide(w, w.ap1, rid).json()["status"] == "APPROVED"
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": edited()}, headers=w.des)  # a real change AFTER approval
    got = w.client.get(f"{V1}/approvals/{rid}", headers=w.admin).json()
    assert got["status"] == "CANCELLED"
    p = publish(w, w.des)
    assert p.status_code == 409 and code(p) == "APPROVAL_REQUIRED"  # the old approval does not cover the new content
    acts = [(a["action"], a["detail"].get("reason")) for a in w.client.get(f"{V1}/audit?limit=100", headers=w.admin).json()["items"]]
    assert ("approval.cancel", "draft edited") in acts


def test_a_tampered_draft_cannot_be_approved_or_published_under_an_old_checksum(w):
    policy(w, w.admin)
    rid = ask(w, w.des).json()["id"]
    changed = json.dumps(edited())
    with w.eng.begin() as c:  # bypass the API: change the draft's definition directly, so no cancellation happens
        c.execute(text("update flow_versions set definition=:d"), {"d": changed})
    assert code(decide(w, w.ap1, rid)) == "VERSION_CHANGED"  # the approver is not allowed to approve what they did not see
    with w.eng.begin() as c:
        c.execute(text("update flow_versions set definition=:d"), {"d": json.dumps(FLOW)})
    assert decide(w, w.ap1, rid).json()["status"] == "APPROVED"
    with w.eng.begin() as c:
        c.execute(text("update flow_versions set definition=:d"), {"d": changed})
    p = publish(w, w.des)
    assert p.status_code == 409 and code(p) == "VERSION_CHANGED"
    assert w.client.get(f"{V1}/approvals/{rid}", headers=w.admin).json()["status"] == "APPROVED"  # not consumed by the refused publish


def test_who_may_request_decide_and_manage_the_policy(w):
    assert w.client.put(f"{V1}/approval-policies/publish", json={"required_approvals": 1, "ttl_hours": 24}, headers=w.des).status_code == 403
    _, scoped_admin = make_user(w, w.admin, "scoped@acme.com", "Administrator", env="DEV")
    assert w.client.put(f"{V1}/approval-policies/publish", json={"required_approvals": 1, "ttl_hours": 24}, headers=scoped_admin).status_code == 403  # org-level: needs global env.manage
    policy(w, w.admin)
    pol = w.client.get(f"{V1}/approval-policies", headers=w.des).json()
    assert pol["publish"] == {"enabled": True, "required_approvals": 1, "ttl_hours": 72, "can_manage": False}
    assert code(ask(w, w.viewer)) == "FORBIDDEN"  # a Viewer cannot publish, so cannot ask to
    rid = ask(w, w.des).json()["id"]
    seen = w.client.get(f"{V1}/approvals/{rid}", headers=w.prod_ap).json()
    assert seen["can_decide"] is False
    d = decide(w, w.prod_ap, rid)
    assert d.status_code == 403  # approval.decide held only for PROD does not cover an org-level action
    assert w.client.get(f"{V1}/approvals/{rid}", headers=w.ap1).json()["can_decide"] is True
    assert w.client.delete(f"{V1}/approval-policies/publish", headers=w.des).status_code == 403
    assert w.client.delete(f"{V1}/approval-policies/publish", headers=w.admin).status_code == 200
    assert w.client.delete(f"{V1}/approval-policies/publish", headers=w.admin).status_code == 404
    assert publish(w, w.des).status_code == 200  # no policy: publishing is direct again


def test_request_validation_and_one_live_request_per_draft(w):
    policy(w, w.admin)
    assert code(ask(w, w.des, environment="PROD")) == "INVALID"
    assert w.client.post(f"{V1}/approvals", json={"flow": "emp", "reason": "deploy w/o env", "version": 1}, headers=w.des).status_code == 422
    assert ask(w, w.des).status_code == 201
    assert code(ask(w, w.des)) == "REQUEST_EXISTS"
    # an invalid draft is refused up front: approvers are never asked to approve something publish would reject
    bad = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}}], "edges": []}
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": bad}, headers=w.des)
    r = ask(w, w.des)
    assert r.status_code == 422 and code(r) == "FLOW_INVALID"
    pub = publish(w, w.des)
    assert pub.status_code == 422  # and publishing it is refused for validity before approval is even considered


def test_expired_approval_is_not_honoured(w):
    policy(w, w.admin, ttl=1)
    rid = ask(w, w.des).json()["id"]
    decide(w, w.ap1, rid)
    with w.eng.begin() as c:
        c.execute(text("update approval_requests set expires_at='2000-01-01 00:00:00'"))
    p = publish(w, w.des)
    assert p.status_code == 409 and code(p) == "APPROVAL_REQUIRED"
    assert w.client.get(f"{V1}/approvals/{rid}", headers=w.admin).json()["status"] == "EXPIRED"
    assert ask(w, w.des).status_code == 201  # expiry frees the slot


def test_publish_approval_does_not_stand_in_for_a_deploy_approval(w):
    policy(w, w.admin)
    assert w.client.put(f"{V1}/approval-policies/DEV", json={"required_approvals": 1, "ttl_hours": 24}, headers=w.admin).status_code == 200
    rid = ask(w, w.des).json()["id"]
    decide(w, w.ap1, rid)
    assert publish(w, w.des).status_code == 200
    d = w.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "DEV"}, headers=w.des)
    assert d.status_code == 409 and code(d) == "APPROVAL_REQUIRED"  # separate gate, separate approval
    items = w.client.get(f"{V1}/approval-policies", headers=w.admin).json()["items"]
    assert next(i for i in items if i["environment"] == "DEV")["enabled"] and w.client.get(f"{V1}/approvals", headers=w.admin).json()["items"][0]["action"] == "publish"


def test_listing_dashboard_and_notification_see_publish_requests(w):
    policy(w, w.admin)
    rid = ask(w, w.des).json()["id"]
    items = w.client.get(f"{V1}/approvals?status=PENDING", headers=w.ap1).json()["items"]
    assert [(i["id"], i["action"], i["environment"]) for i in items] == [(rid, "publish", None)]
    assert w.client.get(f"{V1}/dashboard", headers=w.ap1).json()["approvals"]["awaiting_me"] == 1
    assert w.client.get(f"{V1}/dashboard", headers=w.prod_ap).json()["approvals"]["awaiting_me"] == 0  # cannot decide it, so it is not "for you"
    assert w.client.get(f"{V1}/dashboard", headers=w.des).json()["approvals"]["awaiting_me"] == 0
    with w.eng.begin() as c:
        n = c.execute(text("select count(*) from notification_history")).scalar()
    assert n == 0  # no channel configured: nothing queued, and no crash for an environment-less event
    assert w.client.post(f"{V1}/approvals/{rid}/cancel", headers=w.des).json()["status"] == "CANCELLED"
    assert publish(w, w.des).status_code == 409


def test_two_concurrent_publishes_of_one_approval_publish_once(w):
    policy(w, w.admin)
    rid = ask(w, w.des).json()["id"]
    decide(w, w.ap1, rid)
    with ThreadPoolExecutor(2) as ex:
        codes = sorted(f.result().status_code for f in [ex.submit(publish, w, w.des), ex.submit(publish, w, w.des)])
    assert codes[0] == 200 and codes[1] == 409
    pubs = w.client.get(f"{V1}/audit?action=flow.publish", headers=w.admin).json()["items"]
    assert len(pubs) == 1 and pubs[0]["detail"]["approval_request"] == rid  # exactly one publish happened


def test_even_an_administrator_cannot_approve_their_own_publish_request(w):
    policy(w, w.admin)
    rid = ask(w, w.admin).json()["id"]  # the administrator holds flow.publish AND approval.decide
    assert code(decide(w, w.admin, rid)) == "SELF_APPROVAL"
    assert publish(w, w.admin).status_code == 409  # and the policy binds administrators too
    assert decide(w, w.ap1, rid).json()["status"] == "APPROVED"
    assert publish(w, w.admin).status_code == 200

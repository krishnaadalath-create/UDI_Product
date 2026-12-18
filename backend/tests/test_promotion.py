"""Environment promotion: configurable path, preflight, governed promote, rollback, history, comparison, overview."""
import copy

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from test_api import FLOW, V1, ctx, login, make_user, setup_flow  # noqa: F401
from udi.platform import models as m
from udi.platform import promotion as promo


def code(r):
    return r.json().get("error", {}).get("code")


def pre(c, h, env, version=1, flow="emp"):
    return c.client.get(f"{V1}/flows/{flow}/promotion?version={version}&environment={env}", headers=h)


def promote(c, h, env, version=1, note="", flow="emp"):
    return c.client.post(f"{V1}/flows/{flow}/versions/{version}/promote", json={"environment": env, "note": note}, headers=h)


def deploy(c, h, env, version=1):
    return c.client.post(f"{V1}/flows/emp/versions/{version}/deployments", json={"environment": env}, headers=h)


def status(report, key):
    return next(c["status"] for c in report["checks"] if c["key"] == key)


def configure(c, h, env, base):
    r = c.client.put(f"{V1}/connections/files/environments/{env}", json={"settings": {"base_dir": str(base)}}, headers=h)
    assert r.status_code == 200, r.text


def v2_definition():
    d = copy.deepcopy(FLOW)
    d["nodes"][1]["config"]["mappings"][1]["expr"] = "lower(name)"
    return d


@pytest.fixture
def w(ctx):  # noqa: F811
    admin = login(ctx)
    setup_flow(ctx, admin)  # connection 'files' configured for DEV and TEST, draft v1
    assert ctx.client.post(f"{V1}/flows/emp/publish", headers=admin).status_code == 200
    _, des = make_user(ctx, admin, "dana@acme.com", "Designer")
    ctx.admin, ctx.des = admin, des
    ctx.prod = ctx.test.parent / "prod"
    ctx.prod.mkdir(exist_ok=True)
    return ctx


# ---------------------------------------------------------------- the path
def test_default_path_and_a_custom_path_replace_the_hardcoded_order(w):
    p = w.client.get(f"{V1}/promotion-path", headers=w.des).json()
    assert p["stages"] == ["DEV", "TEST", "PROD"] and p["configured"] is False and p["can_manage"] is False
    assert w.client.post(f"{V1}/environments", json={"code": "UAT", "name": "UAT"}, headers=w.admin).status_code == 201
    put = w.client.put(f"{V1}/promotion-path", json={"stages": ["DEV", "TEST", "UAT", "PROD"], "require_successful_run": False}, headers=w.admin)
    assert put.status_code == 200 and put.json()["stages"] == ["DEV", "TEST", "UAT", "PROD"] and put.json()["configured"] is True
    assert deploy(w, w.admin, "DEV").status_code == 201 and deploy(w, w.admin, "TEST").status_code == 201
    r = deploy(w, w.admin, "PROD")  # PROD now follows UAT, not TEST
    assert r.status_code == 409 and code(r) == "PROMOTION_ORDER" and "UAT" in r.json()["error"]["message"]
    assert deploy(w, w.admin, "UAT").status_code == 201 and deploy(w, w.admin, "PROD").status_code == 201
    acts = [(a["action"], a["detail"].get("stages")) for a in w.client.get(f"{V1}/audit?limit=100", headers=w.admin).json()["items"]]
    assert ("promotion.path_set", ["DEV", "TEST", "UAT", "PROD"]) in acts
    assert w.client.delete(f"{V1}/promotion-path", headers=w.admin).status_code == 200
    assert w.client.delete(f"{V1}/promotion-path", headers=w.admin).status_code == 404
    assert w.client.get(f"{V1}/promotion-path", headers=w.admin).json()["configured"] is False


def test_only_global_environment_managers_can_set_the_path_and_it_is_validated(w):
    body = {"stages": ["DEV", "TEST"], "require_successful_run": False}
    assert w.client.put(f"{V1}/promotion-path", json=body, headers=w.des).status_code == 403
    _, scoped = make_user(w, w.admin, "scoped@acme.com", "Administrator", env="DEV")
    assert w.client.put(f"{V1}/promotion-path", json=body, headers=scoped).status_code == 403  # org-level
    for bad in ({"stages": ["DEV"]}, {"stages": ["DEV", "DEV"]}, {"stages": ["DEV", "NOPE"]}, {"stages": []}):
        assert w.client.put(f"{V1}/promotion-path", json=bad, headers=w.admin).status_code == 422
    assert w.client.get(f"{V1}/promotion-path").status_code == 401


def test_an_environment_outside_the_path_has_no_ordering_rule(w):
    assert w.client.post(f"{V1}/environments", json={"code": "SANDBOX", "name": "Sandbox"}, headers=w.admin).status_code == 201
    r = pre(w, w.admin, "SANDBOX").json()
    assert status(r, "order") == "info" and r["previous_stage"] is None


# ---------------------------------------------------------------- preflight and promote
def test_preflight_explains_blockers_and_promote_refuses_until_they_clear(w):
    r = pre(w, w.admin, "TEST").json()
    assert r["can_promote"] is False and r["blockers"] == ["order"] and r["previous_stage"] == "DEV"
    assert status(r, "published") == "pass" and status(r, "tested") == "warn"
    assert status(r, "connections") == "warn" and "has not been tested in TEST" in next(c for c in r["checks"] if c["key"] == "connections")["message"]  # configured, never tested
    assert w.client.post(f"{V1}/connections/files/test?environment=TEST", headers=w.admin).json()["ok"] is True
    assert status(pre(w, w.admin, "TEST").json(), "connections") == "pass"
    blocked = promote(w, w.admin, "TEST")
    assert blocked.status_code == 409 and code(blocked) == "PROMOTION_BLOCKED" and blocked.json()["error"]["blockers"] == ["order"]
    assert any(c["key"] == "order" and c["status"] == "fail" for c in blocked.json()["error"]["checks"])
    assert deploy(w, w.admin, "DEV").status_code == 201
    ok = pre(w, w.admin, "TEST").json()
    assert ok["can_promote"] is True and ok["changes"]["baseline"] is False and ok["changes"]["added"] == ["m", "s", "t"]
    done = promote(w, w.admin, "TEST")
    assert done.status_code == 201 and done.json()["from_environment"] == "DEV" and done.json()["rollback"] is False
    again = promote(w, w.admin, "TEST")
    assert code(again) == "PROMOTION_BLOCKED" and "active" in again.json()["error"]["blockers"]  # already the active version
    hist = w.client.get(f"{V1}/flows/emp/deployments", headers=w.admin).json()["items"]
    assert [(h["environment"], h["via"], h["from_environment"], h["active"]) for h in hist] == [("TEST", "promote", "DEV", True), ("DEV", "deploy", None, True)]
    acts = {a["action"]: a["detail"] for a in w.client.get(f"{V1}/audit?limit=100", headers=w.admin).json()["items"]}
    assert acts["flow.promote"]["from_environment"] == "DEV" and acts["flow.promote"]["changes"]["added"] == 3


def test_draft_versions_cannot_be_promoted_and_permissions_are_environment_scoped(w):
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": v2_definition()}, headers=w.admin)
    r = pre(w, w.admin, "DEV", version=2).json()
    assert status(r, "published") == "fail" and promote(w, w.admin, "DEV", version=2).status_code == 409
    _, op = make_user(w, w.admin, "ops@acme.com", "Operator", env="TEST")  # Operators cannot deploy at all
    assert pre(w, op, "TEST").status_code == 403 and promote(w, op, "TEST").status_code == 403
    _, des_test = make_user(w, w.admin, "t@acme.com", "Designer", env="TEST")  # may promote INTO TEST only
    assert pre(w, des_test, "DEV").status_code == 403


def test_connections_must_be_configured_in_the_target_and_promotion_never_edits_them(w):
    assert deploy(w, w.admin, "DEV").status_code == 201 and deploy(w, w.admin, "TEST").status_code == 201
    r = pre(w, w.admin, "PROD").json()
    conn = next(c for c in r["checks"] if c["key"] == "connections")
    assert conn["status"] == "fail" and "'files' is not configured for PROD" in conn["message"] and r["can_promote"] is False
    assert promote(w, w.admin, "PROD").json()["error"]["blockers"] == ["connections"]
    configure(w, w.admin, "PROD", w.test)  # copied the TEST endpoint by mistake
    r = pre(w, w.admin, "PROD").json()
    conn = next(c for c in r["checks"] if c["key"] == "connections")
    assert conn["status"] == "warn" and any("exactly the same endpoint settings" in i["message"] for i in conn["items"])
    assert r["can_promote"] is True  # a warning, not a block
    with Session(w.eng) as s:
        before = sorted((c.connection_id, c.environment_id, str(c.settings), c.secret_ref, c.status) for c in s.scalars(select(m.ConnectionEnvConfig)))
    assert promote(w, w.admin, "PROD").status_code == 201
    with Session(w.eng) as s:
        after = sorted((c.connection_id, c.environment_id, str(c.settings), c.secret_ref, c.status) for c in s.scalars(select(m.ConnectionEnvConfig)))
    assert before == after  # promotion touched no connection configuration


def test_require_successful_run_gate_applies_to_promote_and_to_plain_deploy(w):
    assert w.client.put(f"{V1}/promotion-path", json={"stages": ["DEV", "TEST", "PROD"], "require_successful_run": True}, headers=w.admin).status_code == 200
    assert deploy(w, w.admin, "DEV").status_code == 201
    r = pre(w, w.admin, "TEST").json()
    assert status(r, "tested") == "fail" and r["blockers"] == ["tested"]
    d = deploy(w, w.admin, "TEST")  # the old deploy endpoint cannot be used to skip the gate
    assert d.status_code == 409 and code(d) == "PROMOTION_NOT_PROVEN"
    run = w.client.post(f"{V1}/executions", json={"flow": "emp", "environment": "DEV", "version": 1}, headers=w.admin)
    assert run.status_code == 202 and run.json()["status"] == "SUCCEEDED"
    assert status(pre(w, w.admin, "TEST").json(), "tested") == "pass"
    assert promote(w, w.admin, "TEST").status_code == 201


# ---------------------------------------------------------------- active version and rollback
def test_rollback_makes_the_older_version_active_for_real_and_needs_a_note(w):
    assert deploy(w, w.admin, "DEV").status_code == 201
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": v2_definition()}, headers=w.admin)
    assert w.client.post(f"{V1}/flows/emp/publish", headers=w.admin).json()["version"] == 2
    assert deploy(w, w.admin, "DEV", version=2).status_code == 201
    sid = w.client.post(f"{V1}/schedules", json={"name": "n", "flow": "emp", "environment": "DEV", "kind": "interval", "spec": {"every": 1, "unit": "hours"}},
                        headers=w.admin).json()["id"]  # an UNPINNED schedule always runs the active version

    def run():
        r = w.client.post(f"{V1}/schedules/{sid}/run-now", headers=w.admin)
        assert r.status_code == 202, r.text
        assert r.json()["status"] == "SUCCEEDED"
        return w.client.get(f"{V1}/executions?limit=1", headers=w.admin).json()["items"][0]["version"]
    assert run() == 2  # v2 is active
    r = pre(w, w.admin, "DEV", version=1).json()
    assert r["rollback"] is True and r["active_version"] == 2 and status(r, "active") == "warn" and r["can_promote"] is True
    no_note = promote(w, w.admin, "DEV", version=1)
    assert no_note.status_code == 422 and code(no_note) == "NOTE_REQUIRED"
    ok = promote(w, w.admin, "DEV", version=1, note="v2 broke the name column")
    assert ok.status_code == 201 and ok.json()["rollback"] is True and ok.json()["replaced_version"] == 2
    assert run() == 1  # a rollback really changes what runs
    hist = w.client.get(f"{V1}/flows/emp/deployments", headers=w.admin).json()["items"]
    assert hist[0]["version"] == 1 and hist[0]["rollback"] is True and hist[0]["note"] == "v2 broke the name column" and hist[0]["active"] is True
    assert [h["active"] for h in hist].count(True) == 1
    fwd = promote(w, w.admin, "DEV", version=2)  # and forward again
    assert fwd.status_code == 201 and fwd.json()["rollback"] is False


# ---------------------------------------------------------------- approval interplay
def test_promotion_to_an_environment_with_approval_needs_and_consumes_one(w):
    configure(w, w.admin, "PROD", w.prod)
    assert w.client.put(f"{V1}/approval-policies/PROD", json={"required_approvals": 1, "ttl_hours": 24}, headers=w.admin).status_code == 200
    _, ap = make_user(w, w.admin, "al@acme.com", "Approver")
    assert deploy(w, w.admin, "DEV").status_code == 201 and deploy(w, w.admin, "TEST").status_code == 201
    r = pre(w, w.des, "PROD").json()
    assert status(r, "approval") == "fail" and r["blockers"] == ["approval"]
    req = w.client.post(f"{V1}/approvals", json={"flow": "emp", "version": 1, "environment": "PROD", "reason": "month-end"}, headers=w.des).json()
    assert status(pre(w, w.des, "PROD").json(), "approval") == "fail"  # pending is still a blocker
    assert w.client.post(f"{V1}/approvals/{req['id']}/approve", json={"comment": "ok"}, headers=ap).status_code == 200
    r = pre(w, w.des, "PROD").json()
    assert status(r, "approval") == "pass" and r["can_promote"] is True
    assert promote(w, w.des, "PROD").status_code == 201
    assert w.client.get(f"{V1}/approvals/{req['id']}", headers=w.admin).json()["status"] == "CONSUMED"
    hist = w.client.get(f"{V1}/flows/emp/deployments", headers=w.admin).json()["items"]
    assert hist[0]["environment"] == "PROD" and hist[0]["approval_request"] == req["id"]
    again = promote(w, w.des, "PROD")
    assert again.status_code == 409  # already active


def test_an_older_previously_deployed_version_can_be_approved_and_rolled_back(w):
    configure(w, w.admin, "PROD", w.prod)
    for e in ("DEV", "TEST", "PROD"):
        assert deploy(w, w.admin, e).status_code == 201
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": v2_definition()}, headers=w.admin)
    w.client.post(f"{V1}/flows/emp/publish", headers=w.admin)
    for e in ("DEV", "TEST", "PROD"):
        assert deploy(w, w.admin, e, version=2).status_code == 201
    w.client.put(f"{V1}/approval-policies/PROD", json={"required_approvals": 1, "ttl_hours": 24}, headers=w.admin)
    _, ap = make_user(w, w.admin, "al@acme.com", "Approver")
    ask = w.client.post(f"{V1}/approvals", json={"flow": "emp", "version": 1, "environment": "PROD", "reason": "roll back v2"}, headers=w.des)
    assert ask.status_code == 201  # v1 was deployed to PROD before, but it is not the ACTIVE version, so approval can be requested
    w.client.post(f"{V1}/approvals/{ask.json()['id']}/approve", json={"comment": "go"}, headers=ap)
    assert promote(w, w.des, "PROD", version=1, note="v2 wrong").status_code == 201


# ---------------------------------------------------------------- comparison and overview
def test_compare_shows_which_settings_changed(w):
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": v2_definition()}, headers=w.admin)
    w.client.post(f"{V1}/flows/emp/publish", headers=w.admin)
    c = w.client.get(f"{V1}/flows/emp/compare?from_version=1&to_version=2", headers=w.des).json()
    assert c["added"] == [] and c["removed"] == [] and [x["node"] for x in c["changed"]] == ["m"] and c["identical"] is False
    ch = c["changed"][0]["config"][0]
    assert ch["key"] == "mappings" and "upper(name)" in ch["from"] and "lower(name)" in ch["to"]
    same = w.client.get(f"{V1}/flows/emp/compare?from_version=1&to_version=1", headers=w.des).json()
    assert same["identical"] is True and same["changed"] == []
    assert w.client.get(f"{V1}/flows/emp/compare?from_version=1&to_version=9", headers=w.des).status_code == 404
    d = promo.diff_detail({"nodes": [{"id": "a", "type": "source", "config": {"x": 1}}], "edges": [], "chunk_size": 10},
                          {"nodes": [{"id": "a", "type": "source", "config": {"x": 2}}, {"id": "b", "type": "target", "config": {}}], "edges": [{"source": "a", "target": "b"}], "chunk_size": 50})
    assert d["added"] == ["b"] and d["edges_added"] == [{"source": "a", "target": "b"}] and d["settings"] == [{"key": "chunk_size", "from": "10", "to": "50"}]


def test_overview_matrix_shows_active_versions_and_where_a_stage_is_ahead(w):
    deploy(w, w.admin, "DEV"); deploy(w, w.admin, "TEST")
    w.client.put(f"{V1}/flows/emp/draft", json={"definition": v2_definition()}, headers=w.admin)
    w.client.post(f"{V1}/flows/emp/publish", headers=w.admin)
    deploy(w, w.admin, "DEV", version=2)
    o = w.client.get(f"{V1}/promotions/overview", headers=w.des).json()
    row = next(i for i in o["items"] if i["flow"] == "emp")
    assert o["stages"] == ["DEV", "TEST", "PROD"] and row["latest_published"] == 2
    assert row["cells"]["DEV"]["version"] == 2 and row["cells"]["TEST"]["version"] == 1 and row["cells"]["PROD"] is None
    assert row["pending"] == [{"from": "DEV", "to": "TEST", "version": 2, "replaces": 1}, {"from": "TEST", "to": "PROD", "version": 1, "replaces": None}]  # DEV is ahead of TEST, TEST is ahead of PROD
    _, op = make_user(w, w.admin, "ops@acme.com", "Operator", env="TEST")
    o2 = w.client.get(f"{V1}/promotions/overview", headers=op).json()
    assert o2["stages"] == ["TEST"] and list(o2["items"][0]["cells"]) == ["TEST"]  # only environments the caller may see
    hist = w.client.get(f"{V1}/flows/emp/deployments", headers=op).json()["items"]
    assert {h["environment"] for h in hist} == {"TEST"}


def test_licence_lapse_blocks_promotion_in_the_checklist_and_the_action(ctx):
    from fastapi.testclient import TestClient
    from udi.api.app import Settings, create_app
    from udi.platform.licence import LicenceConfig
    admin = login(ctx)
    setup_flow(ctx, admin)
    ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)
    ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "DEV"}, headers=admin)
    app = create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets, login_attempts_per_minute=50, inline_worker=True,
                              licence=LicenceConfig((), True)))  # enforcement on, nothing installed
    c = TestClient(app, raise_server_exceptions=False)
    from test_api import PW
    h = {"Authorization": "Bearer " + c.post(f"{V1}/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}
    r = c.get(f"{V1}/flows/emp/promotion?version=1&environment=TEST", headers=h).json()
    assert status(r, "licence") == "fail" and "licence" in r["blockers"]
    p = c.post(f"{V1}/flows/emp/versions/1/promote", json={"environment": "TEST"}, headers=h)
    assert p.status_code == 409 and code(p) == "PROMOTION_BLOCKED"

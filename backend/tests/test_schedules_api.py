import json

from fastapi.testclient import TestClient
from sqlalchemy import text

from test_api import PW, V1, ctx, login, make_user, setup_flow  # noqa: F401  (ctx is a fixture)
from udi.api.app import Settings, create_app

BODY = {"name": "nightly", "flow": "emp", "environment": "DEV", "kind": "cron", "spec": {"expr": "0 2 * * *"},
        "timezone": "America/New_York"}


def ready(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)
    ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "DEV"}, headers=admin)
    return admin


def test_create_returns_next_run_in_local_time_and_upcoming_times(ctx):
    admin = ready(ctx)
    r = ctx.client.post(f"{V1}/schedules", json=BODY, headers=admin)
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["enabled"] and j["next_run_at"] and len(j["upcoming"]) == 5
    assert all("02:00" in u["local"] and u["local"].endswith(("EST", "EDT")) for u in j["upcoming"])
    assert ctx.client.get(f"{V1}/schedules/{j['id']}", headers=admin).json()["name"] == "nightly"
    assert [s["name"] for s in ctx.client.get(f"{V1}/schedules", headers=admin).json()["items"]] == ["nightly"]


def test_validation_errors_are_specific(ctx):
    admin = ready(ctx)
    cases = [({"spec": {"expr": "* * * *"}}, "5 fields"), ({"timezone": "Mars/Base"}, "unknown time zone"),
             ({"kind": "interval", "spec": {"every": 10, "unit": "seconds"}}, "at least 60"),
             ({"blackouts": [{}]}, "blackout"), ({"kind": "weekly"}, "kind")]
    for over, msg in cases:
        r = ctx.client.post(f"{V1}/schedules", json=BODY | over, headers=admin)
        assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_SCHEDULE" and msg in r.json()["error"]["message"], (over, r.text)
    assert ctx.client.post(f"{V1}/schedules", json=BODY | {"flow": "ghost"}, headers=admin).status_code == 404
    assert ctx.client.post(f"{V1}/schedules", json=BODY | {"environment": "NOPE"}, headers=admin).status_code == 404
    assert ctx.client.post(f"{V1}/schedules", json=BODY | {"retry": {"max_retries": 99}}, headers=admin).status_code == 422
    assert ctx.client.post(f"{V1}/schedules", json=BODY, headers=admin).status_code == 201
    assert ctx.client.post(f"{V1}/schedules", json=BODY, headers=admin).status_code == 409  # duplicate name in env


def test_preview_times_endpoint_for_the_builder(ctx):
    admin = ready(ctx)
    r = ctx.client.post(f"{V1}/schedules/preview", headers=admin, json={
        "kind": "cron", "spec": {"expr": "0 9 * * 1-5"}, "timezone": "Europe/London", "count": 4,
        "blackouts": [{"days": ["MON"]}]})
    t = r.json()["times"]
    assert r.status_code == 200 and len(t) == 4 and all(x["local"].split()[0] in ("Mon", "Tue", "Wed", "Thu", "Fri") for x in t)
    assert all(x["blocked_by_blackout"] == x["local"].startswith("Mon") for x in t)
    assert ctx.client.post(f"{V1}/schedules/preview", headers=admin, json={"kind": "cron", "spec": {"expr": "bad"}}).status_code == 422


def test_permissions_environment_scope_and_org_isolation(ctx):
    admin = ready(ctx)
    _, op_dev = make_user(ctx, admin, "op@acme.com", "Operator", "DEV")
    _, designer = make_user(ctx, admin, "d@acme.com", "Designer", "DEV")
    _, viewer = make_user(ctx, admin, "v@acme.com", "Viewer", "DEV")
    assert ctx.client.post(f"{V1}/schedules", json=BODY, headers=designer).status_code == 403  # designing != scheduling
    assert ctx.client.post(f"{V1}/schedules", json=BODY, headers=viewer).status_code == 403
    assert ctx.client.post(f"{V1}/schedules", json=BODY | {"environment": "TEST"}, headers=op_dev).status_code == 403
    sid = ctx.client.post(f"{V1}/schedules", json=BODY, headers=op_dev).json()["id"]
    assert ctx.client.get(f"{V1}/schedules/{sid}", headers=viewer).status_code == 200  # may read
    assert [s["id"] for s in ctx.client.get(f"{V1}/schedules", headers=viewer).json()["items"]] == [sid]
    for call in (lambda h: ctx.client.put(f"{V1}/schedules/{sid}", json={k: v for k, v in BODY.items() if k not in ("flow", "environment")}, headers=h),
                 lambda h: ctx.client.post(f"{V1}/schedules/{sid}/disable", headers=h),
                 lambda h: ctx.client.delete(f"{V1}/schedules/{sid}", headers=h)):
        assert call(viewer).status_code == 403
    assert ctx.client.post(f"{V1}/schedules/{sid}/run-now", headers=viewer).status_code == 403
    other = login(ctx, "admin@other.com")
    assert ctx.client.get(f"{V1}/schedules", headers=other).json()["items"] == []
    for path in (f"/schedules/{sid}", f"/schedules/{sid}/history"):
        assert ctx.client.get(V1 + path, headers=other).status_code == 404
    assert ctx.client.post(f"{V1}/schedules/{sid}/disable", headers=other).status_code == 404
    assert ctx.client.delete(f"{V1}/schedules/{sid}", headers=other).status_code == 404


def test_update_recomputes_next_run_and_enable_disable_delete_are_audited(ctx):
    admin = ready(ctx)
    j = ctx.client.post(f"{V1}/schedules", json=BODY, headers=admin).json()
    core = {k: v for k, v in BODY.items() if k not in ("flow", "environment")}
    u = ctx.client.put(f"{V1}/schedules/{j['id']}", json=core | {"kind": "interval", "spec": {"every": 2, "unit": "hours"},
                                                                   "timezone": "UTC", "retry": {"max_retries": 3, "delay_seconds": 60}},
                       headers=admin).json()
    assert u["kind"] == "interval" and u["retry"]["max_retries"] == 3 and u["next_run_at"] != j["next_run_at"]
    assert ctx.client.post(f"{V1}/schedules/{j['id']}/disable", headers=admin).json()["enabled"] is False
    assert ctx.client.post(f"{V1}/schedules/{j['id']}/enable", headers=admin).json()["enabled"] is True
    assert ctx.client.delete(f"{V1}/schedules/{j['id']}", headers=admin).status_code == 204
    assert ctx.client.get(f"{V1}/schedules/{j['id']}", headers=admin).status_code == 404
    acts = {e["action"] for e in ctx.client.get(f"{V1}/audit", headers=admin).json()["items"]}
    assert {"schedule.create", "schedule.update", "schedule.disable", "schedule.enable", "schedule.delete"} <= acts


def test_run_now_starts_an_execution_records_history_and_respects_deployment(ctx):
    admin = ready(ctx)
    sid = ctx.client.post(f"{V1}/schedules", json=BODY, headers=admin).json()["id"]
    r = ctx.client.post(f"{V1}/schedules/{sid}/run-now", headers=admin)
    assert r.status_code == 202 and r.json()["status"] == "SUCCEEDED"  # inline worker in this fixture
    h = ctx.client.get(f"{V1}/schedules/{sid}/history", headers=admin).json()["items"]
    assert h[0]["origin"] == "MANUAL" and h[0]["outcome"] == "TRIGGERED" and h[0]["run_id"] == r.json()["id"]
    # flow no longer deployed anywhere reachable: a pinned schedule for an undeployed version is refused + recorded
    s2 = ctx.client.post(f"{V1}/schedules", json=BODY | {"name": "pinned"}, headers=admin).json()["id"]
    ctx.client.put(f"{V1}/flows/emp/draft", json={"definition": json.loads(json.dumps(
        ctx.client.get(f"{V1}/flows/emp/versions", headers=admin).json()["items"][0]["definition"]))}, headers=admin)
    ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)  # v2 published, NOT deployed
    r = ctx.client.put(f"{V1}/schedules/{s2}", json={k: v for k, v in BODY.items() if k not in ("flow", "environment")} | {"name": "pinned", "version": 2}, headers=admin)
    assert r.status_code == 200
    r = ctx.client.post(f"{V1}/schedules/{s2}/run-now", headers=admin)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_DEPLOYED"
    assert ctx.client.get(f"{V1}/schedules/{s2}/history", headers=admin).json()["items"][0]["outcome"] == "SKIPPED_NOT_DEPLOYED"


# ------------------------------------------------------------------ API triggers
def make_trigger(ctx, admin, **over):
    r = ctx.client.post(f"{V1}/triggers", json={"name": "ci", "flow": "emp", "environment": "DEV"} | over, headers=admin)
    assert r.status_code == 201, r.text
    return r.json()


def fire(ctx, t, token=None, headers=True):
    return ctx.client.post(f"{V1}/hooks/{t['id']}", headers={"Authorization": f"Bearer {token or t['token']}"} if headers else {})


def test_trigger_token_is_shown_once_hashed_at_rest_and_starts_a_run(ctx):
    admin = ready(ctx)
    t = make_trigger(ctx, admin)
    assert t["token"].startswith("udi_trg_") and "shown only once" in t["note"]
    lst = ctx.client.get(f"{V1}/triggers", headers=admin)
    assert t["token"] not in lst.text and "token" not in json.dumps(lst.json())
    with ctx.eng.connect() as c:  # not stored in clear
        assert t["token"] not in json.dumps([tuple(r) for r in c.execute(text("select * from execution_triggers"))], default=str)
    r = fire(ctx, t)
    assert r.status_code == 202 and r.json()["status"] == "SUCCEEDED"
    run = ctx.client.get(f"{V1}/executions/{r.json()['id']}", headers=admin).json()
    assert run["flow"] == "emp" and run["environment"] == "DEV"
    assert ctx.client.get(f"{V1}/triggers", headers=admin).json()["items"][0]["last_fired_at"]
    ev = [e for e in ctx.client.get(f"{V1}/audit", headers=admin).json()["items"] if e["action"] == "execution.start"][0]
    assert ev["detail"]["source"] == "trigger" and ev["detail"]["source_ref"] == t["id"]


def test_trigger_authentication_is_uniform_and_cannot_be_enumerated(ctx):
    admin = ready(ctx)
    t = make_trigger(ctx, admin)
    bad = [fire(ctx, t, "wrong"), fire(ctx, {"id": "nope", "token": t["token"]}), fire(ctx, t, headers=False)]
    assert [b.status_code for b in bad] == [401, 401, 401]
    assert len({b.text for b in bad[:2]}) == 1  # unknown id and wrong token are indistinguishable
    ctx2 = ctx.client.post(f"{V1}/hooks/{t['id']}", headers=login(ctx))  # a USER session token is not a trigger token
    assert ctx2.status_code == 401


def test_trigger_disable_rotate_overlap_delete(ctx):
    admin = ready(ctx)
    t = make_trigger(ctx, admin)
    assert ctx.client.post(f"{V1}/triggers/{t['id']}/disable", headers=admin).json()["enabled"] is False
    assert fire(ctx, t).status_code == 403 and fire(ctx, t, "wrong").status_code == 401  # 403 only for a VALID token
    ctx.client.post(f"{V1}/triggers/{t['id']}/enable", headers=admin)
    new = ctx.client.post(f"{V1}/triggers/{t['id']}/rotate-token", headers=admin).json()
    assert fire(ctx, t).status_code == 401  # old token dead immediately
    assert fire(ctx, new).status_code == 202
    assert ctx.client.post(f"{V1}/triggers/{t['id']}/explode", headers=admin).status_code == 404
    assert ctx.client.delete(f"{V1}/triggers/{t['id']}", headers=admin).status_code == 204
    assert fire(ctx, new).status_code == 401
    assert make_trigger(ctx, admin)["id"] != t["id"]


def test_trigger_respects_overlap_and_deployment(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)  # published, not deployed
    t = make_trigger(ctx, admin)
    r = fire(ctx, t)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_DEPLOYED"


def test_trigger_management_permissions_env_scope_and_isolation(ctx):
    admin = ready(ctx)
    _, op_dev = make_user(ctx, admin, "op@acme.com", "Operator", "DEV")
    _, viewer = make_user(ctx, admin, "v@acme.com", "Viewer", "DEV")
    assert ctx.client.post(f"{V1}/triggers", json={"name": "x", "flow": "emp", "environment": "DEV"}, headers=viewer).status_code == 403
    assert ctx.client.post(f"{V1}/triggers", json={"name": "x", "flow": "emp", "environment": "TEST"}, headers=op_dev).status_code == 403
    t = make_trigger(ctx, op_dev, name="mine")
    assert ctx.client.get(f"{V1}/triggers", headers=viewer).json()["items"] == []  # viewers do not see trigger inventory
    other = login(ctx, "admin@other.com")
    assert ctx.client.post(f"{V1}/triggers/{t['id']}/rotate-token", headers=other).status_code == 404
    assert ctx.client.delete(f"{V1}/triggers/{t['id']}", headers=other).status_code == 404
    assert ctx.client.get(f"{V1}/triggers", headers=other).json()["items"] == []


def test_trigger_endpoint_is_rate_limited(ctx):
    admin = ready(ctx)
    t = make_trigger(ctx, admin)
    app = create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets, trigger_calls_per_minute=2,
                              inline_worker=True))
    c = TestClient(app, raise_server_exceptions=False)
    codes = [c.post(f"{V1}/hooks/{t['id']}", headers={"Authorization": f"Bearer {t['token']}"}).status_code for _ in range(4)]
    assert codes[2:] == [429, 429] and codes[0] == 202

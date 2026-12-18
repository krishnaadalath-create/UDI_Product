import json

from fastapi.testclient import TestClient

from test_api import FLOW, PW, V1, ctx, login, make_user, setup_flow  # noqa: F401  (ctx is a fixture)
from udi.api.app import Settings, create_app

P = f"{V1}/flows/preview"


def body(ctx_, node="t", env="DEV", **kw):
    return {"definition": FLOW, "environment": env, "node": node, **kw}


def test_designer_previews_unsaved_canvas_with_real_data_and_no_side_effects(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    _, designer = make_user(ctx, admin, "d@acme.com", "Designer", "DEV")
    r = ctx.client.post(P, json=body(ctx), headers=designer)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["columns"] == ["id", "NAME"] and [x["NAME"] for x in j["rows"]] == ["ANN", "BOB"]
    assert j["rows_in_sample"] == 2 and j["sources"]["s"]["rows_read"] == 2 and not j["timed_out"]
    # an edit that exists only on the canvas (never saved) is what gets previewed
    edited = json.loads(json.dumps(FLOW)); edited["nodes"][1]["config"]["mappings"][1]["expr"] = "lower(name) + '!'"
    j2 = ctx.client.post(P, json={**body(ctx), "definition": edited}, headers=designer).json()
    assert [x["NAME"] for x in j2["rows"]] == ["ann!", "bob!"]
    # nothing was written, no run was created, no version was changed
    assert not (ctx.dev / "out.csv").exists() and not (ctx.dev / "out.csv.ledger").exists()
    assert ctx.client.get(f"{V1}/executions", headers=admin).json()["items"] == []
    assert ctx.client.get(f"{V1}/flows/emp/versions", headers=admin).json()["items"][0]["definition"] == FLOW


def test_preview_of_a_source_node_and_a_sample_limit(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    j = ctx.client.post(P, json=body(ctx, "s", source_rows=1, limit=1), headers=admin).json()
    assert j["rows"] == [{"id": "1", "name": "ann"}] and j["sources"]["s"]["truncated"] and j["warnings"]


def test_permission_is_required_and_environment_scoped(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    _, viewer = make_user(ctx, admin, "v@acme.com", "Viewer")
    _, operator = make_user(ctx, admin, "o@acme.com", "Operator")
    _, dev_designer = make_user(ctx, admin, "d@acme.com", "Designer", "DEV")
    assert ctx.client.post(P, json=body(ctx)).status_code == 401
    assert ctx.client.post(P, json=body(ctx), headers=viewer).status_code == 403
    assert ctx.client.post(P, json=body(ctx), headers=operator).status_code == 403  # operators run, they don't browse data
    assert ctx.client.post(P, json=body(ctx), headers=dev_designer).status_code == 200
    assert ctx.client.post(P, json=body(ctx, env="TEST"), headers=dev_designer).status_code == 403  # other env
    assert ctx.client.post(P, json=body(ctx, env="NOPE"), headers=admin).status_code == 404


def test_each_environment_reads_its_own_data(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    import csv
    with open(ctx.test / "emp.csv", "w", newline="") as f:
        csv.writer(f).writerows([["id", "name"], ["9", "zed"]])
    assert [r["NAME"] for r in ctx.client.post(P, json=body(ctx, env="TEST"), headers=admin).json()["rows"]] == ["ZED"]
    assert [r["NAME"] for r in ctx.client.post(P, json=body(ctx, env="DEV"), headers=admin).json()["rows"]] == ["ANN", "BOB"]


def test_invalid_graph_returns_actionable_422_with_problems(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    bad = json.loads(json.dumps(FLOW)); bad["nodes"][1]["config"]["mappings"][1]["expr"] = "__import__('os')"
    r = ctx.client.post(P, json=body(ctx) | {"definition": bad}, headers=admin)
    assert r.status_code == 422 and r.json()["error"]["code"] == "PREVIEW_INVALID" and r.json()["error"]["problems"]
    r = ctx.client.post(P, json=body(ctx, node="ghost"), headers=admin)
    assert r.status_code == 422 and "unknown node" in r.json()["error"]["message"]
    missing = json.loads(json.dumps(FLOW)); missing["nodes"][0]["config"]["object"] = "nope.csv"
    r = ctx.client.post(P, json=body(ctx) | {"definition": missing}, headers=admin)
    assert r.status_code == 422 and "NOT_FOUND" in r.json()["error"]["message"]
    assert ctx.client.post(P, json=body(ctx, limit=5000), headers=admin).status_code == 422  # bounded by the API
    assert ctx.client.post(P, json={"environment": "DEV", "node": "t"}, headers=admin).status_code == 422


def test_audit_records_who_previewed_what_but_never_row_data(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    ctx.client.post(P, json=body(ctx) | {"flow": "emp"}, headers=admin)
    items = [e for e in ctx.client.get(f"{V1}/audit", headers=admin).json()["items"] if e["action"] == "flow.preview"]
    assert len(items) == 1 and items[0]["entity_id"] == "emp" and items[0]["environment"] == "DEV"
    assert items[0]["detail"]["rows_returned"] == 2 and items[0]["detail"]["node"] == "t"
    blob = json.dumps(items)
    assert "ANN" not in blob and "ann" not in blob and "bob" not in blob


def test_secrets_are_used_but_never_returned(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    ctx.client.put(f"{V1}/connections/files/environments/DEV", json={"settings": {"base_dir": str(ctx.dev)},
                                                                    "secrets": {"api_note": "TOPSECRET-123"}}, headers=admin)
    r = ctx.client.post(P, json=body(ctx), headers=admin)
    assert r.status_code == 200 and "TOPSECRET-123" not in r.text


def test_other_organizations_connections_are_not_reachable(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    other = login(ctx, "admin@other.com")
    r = ctx.client.post(P, json=body(ctx), headers=other)
    assert r.status_code == 422 and "unknown connection" in r.json()["error"]["message"]


def test_preview_is_rate_limited_per_user(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    app = create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets, previews_per_minute=2,
                              login_attempts_per_minute=99))
    c = TestClient(app, raise_server_exceptions=False)
    tok = c.post(f"{V1}/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]
    h = {"Authorization": "Bearer " + tok}
    assert [c.post(P, json=body(ctx), headers=h).status_code for _ in range(4)] == [200, 200, 429, 429]


def test_environment_scoped_designer_can_design_org_level_flows_but_not_touch_other_environments(ctx):
    """Regression: flows are org-level; a DEV-only designer must be able to list/create/edit/publish them, while
    deploy / execute / preview / connection config remain strictly per-environment."""
    admin = login(ctx)
    setup_flow(ctx, admin)
    _, d = make_user(ctx, admin, "dev@acme.com", "Designer", "DEV")
    assert [f["code"] for f in ctx.client.get(f"{V1}/flows", headers=d).json()["items"]] == ["emp"]
    assert ctx.client.get(f"{V1}/connections", headers=d).status_code == 200
    assert ctx.client.post(f"{V1}/flows", json={"code": "mine", "name": "m", "definition": FLOW}, headers=d).status_code == 201
    assert ctx.client.put(f"{V1}/flows/mine/draft", json={"definition": FLOW}, headers=d).status_code == 200
    assert ctx.client.post(f"{V1}/flows/mine/publish", headers=d).status_code == 200
    dep = lambda env: ctx.client.post(f"{V1}/flows/mine/versions/1/deployments", json={"environment": env}, headers=d)  # noqa: E731
    assert dep("TEST").status_code == 403 and dep("DEV").status_code == 201
    assert ctx.client.post(P, json=body(ctx, env="TEST"), headers=d).status_code == 403
    assert ctx.client.put(f"{V1}/connections/files/environments/DEV", json={"settings": {}}, headers=d).status_code == 403  # no connection.manage
    _, v = make_user(ctx, admin, "v2@acme.com", "Viewer", "DEV")
    assert ctx.client.get(f"{V1}/flows", headers=v).status_code == 200
    assert ctx.client.post(f"{V1}/flows", json={"code": "nope", "name": "n", "definition": FLOW}, headers=v).status_code == 403
    nobody = ctx.client.post(f"{V1}/users", json={"email": "z@acme.com", "password": PW + "!"}, headers=admin).json()["id"]
    assert nobody  # a user with NO role assignment sees nothing
    z = login(ctx, "z@acme.com", PW + "!")
    assert ctx.client.get(f"{V1}/flows", headers=z).status_code == 403

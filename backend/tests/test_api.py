import csv
import json

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from udi.api.app import Settings, create_app
from udi.engine.store import md as exec_md
from udi.platform import models as m
from udi.platform.bootstrap import bootstrap, seed_rbac
from udi.platform.security import InMemorySecrets

PW = "correct-horse-battery"
V1 = "/api/v1"


@pytest.fixture
def ctx(tmp_path):
    url = f"sqlite:///{(tmp_path / 'udi.db').as_posix()}"
    eng = create_engine(url)
    m.Base.metadata.create_all(eng)
    exec_md.create_all(eng)
    with Session(eng) as s:
        bootstrap(s, "acme", "Acme", "admin@acme.com", PW)
        bootstrap(s, "other", "Other Org", "admin@other.com", PW)
    secrets = InMemorySecrets()
    app = create_app(Settings(database_url=url, jwt_secret="x" * 40, secrets=secrets, login_attempts_per_minute=50,
                              inline_worker=True))
    client = TestClient(app, raise_server_exceptions=False)
    dev, test = tmp_path / "dev", tmp_path / "test"
    dev.mkdir(); test.mkdir()
    for d in (dev, test):
        with open(d / "emp.csv", "w", newline="") as f:
            w = csv.writer(f); w.writerows([["id", "name"], ["1", "ann"], ["2", "bob"]])
    return type("C", (), dict(client=client, eng=eng, secrets=secrets, dev=dev, test=test, url=url, app=app))


def login(c, email="admin@acme.com", pw=PW):
    r = c.client.post(f"{V1}/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def make_user(c, admin, email, role, env=None):
    uid = c.client.post(f"{V1}/users", json={"email": email, "password": PW + "!"}, headers=admin).json()["id"]
    r = c.client.post(f"{V1}/users/{uid}/roles", json={"role": role, "environment": env}, headers=admin)
    assert r.status_code == 201, r.text
    return uid, login(c, email, PW + "!")


FLOW = {"nodes": [
    {"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}},
    {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"},
                                                      {"target": "NAME", "expr": "upper(name)"}]}},
    {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}],
    "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}


def setup_flow(c, admin):
    assert c.client.post(f"{V1}/connections", json={"code": "files", "name": "Files", "connector_type": "csv"},
                         headers=admin).status_code == 201
    for env, d in (("DEV", c.dev), ("TEST", c.test)):
        r = c.client.put(f"{V1}/connections/files/environments/{env}", json={"settings": {"base_dir": str(d)}},
                         headers=admin)
        assert r.status_code == 200, r.text
    assert c.client.post(f"{V1}/flows", json={"code": "emp", "name": "Emp", "definition": FLOW},
                         headers=admin).status_code == 201


def read(d, name):
    with open(d / name, newline="") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------- authn
def test_login_logout_paths_and_deactivation(ctx):
    admin = login(ctx)
    assert ctx.client.get(f"{V1}/me").status_code == 401
    assert ctx.client.get(f"{V1}/me", headers={"Authorization": "Bearer garbage"}).status_code == 401
    assert ctx.client.post(f"{V1}/auth/login", json={"email": "admin@acme.com", "password": "nope"}).status_code == 401
    assert ctx.client.post(f"{V1}/auth/login", json={"email": "ghost@x.com", "password": "nope"}).status_code == 401
    uid, viewer = make_user(ctx, admin, "v@acme.com", "Viewer")
    assert ctx.client.get(f"{V1}/me", headers=viewer).status_code == 200
    assert ctx.client.post(f"{V1}/users/{uid}/deactivate", headers=admin).status_code == 200
    assert ctx.client.get(f"{V1}/me", headers=viewer).status_code == 401  # immediate effect
    assert ctx.client.post(f"{V1}/auth/login", json={"email": "v@acme.com", "password": PW + "!"}).status_code == 401


def test_login_rate_limit(ctx):
    app = create_app(Settings(database_url=ctx.url, jwt_secret="y" * 40, login_attempts_per_minute=3))
    c = TestClient(app, raise_server_exceptions=False)
    codes = [c.post(f"{V1}/auth/login", json={"email": "admin@acme.com", "password": "bad"}).status_code
             for _ in range(5)]
    assert codes == [401, 401, 401, 429, 429]


def test_weak_jwt_secret_rejected():
    with pytest.raises(ValueError):
        Settings(database_url="sqlite://", jwt_secret="short")


# ---------------------------------------------------------------- authz
def test_rbac_enforced_in_backend(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    _, viewer = make_user(ctx, admin, "v@acme.com", "Viewer")
    _, designer = make_user(ctx, admin, "d@acme.com", "Designer")
    assert ctx.client.get(f"{V1}/flows", headers=viewer).status_code == 200
    for method, path, body in [("post", "/flows", {"code": "zz", "name": "z", "definition": FLOW}),
                               ("post", "/connections", {"code": "cc", "name": "c", "connector_type": "csv"}),
                               ("post", "/users", {"email": "q@acme.com", "password": PW + "!"}),
                               ("post", "/environments", {"code": "QA", "name": "QA"}),
                               ("post", "/flows/emp/publish", None)]:
        assert getattr(ctx.client, method)(V1 + path, json=body, headers=viewer).status_code == 403, path
    assert ctx.client.get(f"{V1}/audit", headers=designer).status_code == 403
    assert ctx.client.post(f"{V1}/flows", json={"code": "d1", "name": "d", "definition": FLOW},
                           headers=designer).status_code == 201
    assert ctx.client.post(f"{V1}/executions", json={"flow": "emp", "version": 1, "environment": "DEV"},
                           headers=designer).status_code == 403  # designers cannot execute


def test_environment_scoped_access_and_cross_env_isolation(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    assert ctx.client.post(f"{V1}/flows/emp/publish", headers=admin).status_code == 200
    for e in ("DEV", "TEST"):
        assert ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": e},
                               headers=admin).status_code == 201
    _, op_dev = make_user(ctx, admin, "op@acme.com", "Operator", "DEV")
    ok = ctx.client.post(f"{V1}/executions", json={"flow": "emp", "version": 1, "environment": "DEV"}, headers=op_dev)
    assert ok.status_code == 202 and ok.json()["status"] == "SUCCEEDED"
    denied = ctx.client.post(f"{V1}/executions", json={"flow": "emp", "version": 1, "environment": "TEST"},
                             headers=op_dev)
    assert denied.status_code == 403
    # a TEST execution made by admin is invisible to the DEV-only operator
    t = ctx.client.post(f"{V1}/executions", json={"flow": "emp", "version": 1, "environment": "TEST"}, headers=admin)
    rid = t.json()["id"]
    assert ctx.client.get(f"{V1}/executions/{rid}", headers=op_dev).status_code == 403
    assert ctx.client.get(f"{V1}/executions/{rid}/errors", headers=op_dev).status_code == 403
    assert ctx.client.post(f"{V1}/executions/{rid}/retry", json={}, headers=op_dev).status_code == 403
    assert [e["code"] for e in ctx.client.get(f"{V1}/environments", headers=op_dev).json()["items"]] == ["DEV"]


def test_cross_organization_isolation(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    other = login(ctx, "admin@other.com")
    assert ctx.client.get(f"{V1}/flows", headers=other).json()["items"] == []
    assert ctx.client.post(f"{V1}/flows/emp/publish", headers=other).status_code == 404
    assert ctx.client.get(f"{V1}/connections", headers=other).json()["items"] == []
    assert ctx.client.get(f"{V1}/audit?limit=500", headers=other).json()["items"] is not None
    assert all(e["entity_id"] != "emp" for e in ctx.client.get(f"{V1}/audit", headers=other).json()["items"])
    assert ctx.client.put(f"{V1}/connections/files/environments/DEV", json={"settings": {}},
                          headers=other).status_code == 404


# ---------------------------------------------------------------- secrets
def test_secrets_never_exposed_or_persisted_in_clear(ctx):
    admin = login(ctx)
    ctx.client.post(f"{V1}/connections", json={"code": "db", "name": "DB", "connector_type": "database"}, headers=admin)
    bad = ctx.client.put(f"{V1}/connections/db/environments/DEV", json={"settings": {"password": "x"}}, headers=admin)
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "SECRET_IN_SETTINGS"
    r = ctx.client.put(f"{V1}/connections/db/environments/DEV",
                       json={"settings": {"url": "sqlite://"}, "secrets": {"password": "S3CR3T-VALUE"}}, headers=admin)
    assert r.json()["has_secret"] is True
    blob = json.dumps([ctx.client.get(f"{V1}/connections", headers=admin).json(),
                       ctx.client.get(f"{V1}/audit", headers=admin).json()], default=str)
    assert "S3CR3T-VALUE" not in blob and "has_secret" in blob
    with Session(ctx.eng) as s:  # not in any DB row either
        cfg = s.scalars(select(m.ConnectionEnvConfig)).first()
        assert "S3CR3T-VALUE" not in json.dumps(cfg.settings) and cfg.secret_ref
    assert list(ctx.secrets.get(cfg.secret_ref).values()) == ["S3CR3T-VALUE"]


# ---------------------------------------------------------------- lifecycle / immutability / promotion
def test_publish_immutability_and_new_draft(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    p = ctx.client.post(f"{V1}/flows/emp/publish", headers=admin).json()
    assert p["status"] == "PUBLISHED" and len(p["checksum"]) == 64
    assert ctx.client.post(f"{V1}/flows/emp/publish", headers=admin).status_code == 409
    changed = json.loads(json.dumps(FLOW)); changed["nodes"][1]["config"]["mappings"][1]["expr"] = "lower(name)"
    d = ctx.client.put(f"{V1}/flows/emp/draft", json={"definition": changed}, headers=admin).json()
    assert d["version"] == 2 and d["status"] == "DRAFT"
    vs = ctx.client.get(f"{V1}/flows/emp/versions", headers=admin).json()["items"]
    assert vs[0]["definition"] == FLOW and vs[0]["status"] == "PUBLISHED"  # v1 untouched
    with Session(ctx.eng) as s:  # ORM-level guard
        v1 = s.scalars(select(m.FlowVersion).where(m.FlowVersion.version == 1)).one()
        v1.definition = {"nodes": [], "edges": []}
        with pytest.raises(m.ImmutableError):
            s.commit()


def test_publish_blocks_invalid_flow(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    bad = json.loads(json.dumps(FLOW)); bad["nodes"][2]["config"]["connection"] = "nonexistent"
    ctx.client.put(f"{V1}/flows/emp/draft", json={"definition": bad}, headers=admin)
    r = ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)
    assert r.status_code == 422 and "unknown connection" in r.json()["error"]["message"]
    assert ctx.client.post(f"{V1}/flows/emp/validate", headers=admin).json()["valid"] is False


def test_promotion_order_and_deploy_required_for_execution(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    ex = {"flow": "emp", "version": 1, "environment": "DEV"}
    assert ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "DEV"},
                           headers=admin).status_code == 409  # draft cannot be deployed
    ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)
    assert ctx.client.post(f"{V1}/executions", json=ex, headers=admin).status_code == 409  # not deployed
    assert ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "TEST"},
                           headers=admin).status_code == 409  # must go DEV first
    for e in ("DEV", "TEST"):
        assert ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": e},
                               headers=admin).status_code == 201
    assert ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "PROD"},
                           headers=admin).status_code == 201


def test_same_logical_connection_resolves_per_environment(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    with open(ctx.test / "emp.csv", "w", newline="") as f:
        csv.writer(f).writerows([["id", "name"], ["9", "zed"]])
    ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)
    for e in ("DEV", "TEST"):
        ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": e}, headers=admin)
        r = ctx.client.post(f"{V1}/executions", json={"flow": "emp", "version": 1, "environment": e}, headers=admin)
        assert r.json()["status"] == "SUCCEEDED"
    assert [x["NAME"] for x in read(ctx.dev, "out.csv")] == ["ANN", "BOB"]
    assert [x["NAME"] for x in read(ctx.test, "out.csv")] == ["ZED"]
    run = ctx.client.get(f"{V1}/executions/{r.json()['id']}", headers=admin).json()
    assert run["environment"] == "TEST" and run["version"] == 1


def test_connection_test_discovery_and_audit(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    t = ctx.client.post(f"{V1}/connections/files/test?environment=DEV", headers=admin).json()
    assert t["ok"] is True
    bad = ctx.client.put(f"{V1}/connections/files/environments/TEST", json={"settings": {"base_dir": "Z:/nope"}},
                         headers=admin)
    assert ctx.client.post(f"{V1}/connections/files/test?environment=TEST", headers=admin).json()["ok"] is False
    sch = ctx.client.post(f"{V1}/connections/files/discover", headers=admin,
                          json={"environment": "DEV", "object": "emp.csv"}).json()
    assert [f["name"] for f in sch["fields"]] == ["id", "name"]
    assert ctx.client.post(f"{V1}/connections/files/discover", headers=admin,
                           json={"environment": "DEV", "object": "../../etc/passwd"}).status_code == 422
    actions = {e["action"] for e in ctx.client.get(f"{V1}/audit", headers=admin).json()["items"]}
    assert {"connection.test", "connection.configure", "flow.create", "auth.login"} <= actions
    types = ctx.client.get(f"{V1}/connector-types", headers=admin).json()["items"]
    assert {"csv", "json", "excel", "database", "rest", "soap", "sftp", "fusion"} <= {t["connector_type"] for t in types}


def test_error_payload_masking_and_retry(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    f = json.loads(json.dumps(FLOW))
    f["nodes"].insert(2, {"id": "v", "type": "validate", "config": {"rules": [
        {"field": "name", "kind": "regex", "pattern": "a.*"}]}})
    f["edges"] = [{"source": "s", "target": "m"}, {"source": "m", "target": "v"}, {"source": "v", "target": "t"}]
    f["nodes"][3]["config"]["key"] = ["id"]
    f["nodes"][1]["config"]["mappings"][1] = {"target": "name", "source": "name"}
    ctx.client.put(f"{V1}/flows/emp/draft", json={"definition": f}, headers=admin)
    assert ctx.client.post(f"{V1}/flows/emp/publish", headers=admin).status_code == 200
    ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "DEV"}, headers=admin)
    rid = ctx.client.post(f"{V1}/executions", json={"flow": "emp", "version": 1, "environment": "DEV"},
                          headers=admin).json()["id"]
    _, viewer = make_user(ctx, admin, "v@acme.com", "Viewer", "DEV")
    _, op = make_user(ctx, admin, "o@acme.com", "Operator", "DEV")
    masked = ctx.client.get(f"{V1}/executions/{rid}/errors", headers=viewer).json()
    clear = ctx.client.get(f"{V1}/executions/{rid}/errors", headers=op).json()
    assert masked["payload_masked"] and masked["items"][0]["payload"]["name"] != "bob"
    assert not clear["payload_masked"] and clear["items"][0]["payload"]["name"] == "bob"
    r = ctx.client.post(f"{V1}/executions/{rid}/retry", json={"targets": ["t"]}, headers=op)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOTHING_TO_RETRY"  # already succeeded
    assert len(read(ctx.dev, "out.csv")) == 1


def test_unknown_run_and_internal_errors_are_safe(ctx):
    admin = login(ctx)
    assert ctx.client.get(f"{V1}/executions/nope", headers=admin).status_code == 404
    assert ctx.client.get(f"{V1}/executions/nope/errors", headers=admin).status_code == 404


# ---------------------------------------------------------------- append-only audit + migrations
def test_audit_is_append_only(ctx):
    login(ctx)
    with Session(ctx.eng) as s:
        a = s.scalars(select(m.AuditEvent)).first()
        a.action = "tampered"
        with pytest.raises(m.ImmutableError):
            s.commit()
    with Session(ctx.eng) as s:
        s.delete(s.scalars(select(m.AuditEvent)).first())
        with pytest.raises(m.ImmutableError):
            s.commit()


def test_alembic_migration_matches_models(tmp_path, monkeypatch):
    monkeypatch.setenv("UDI_DATABASE_URL", f"sqlite:///{(tmp_path / 'mig.db').as_posix()}")
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")
    command.check(cfg)  # raises if models drift from migrations
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


def test_execution_access_is_org_scoped_even_when_env_codes_match(ctx):
    """Regression: both orgs have a DEV environment; org B must not read org A's DEV runs."""
    admin = login(ctx)
    setup_flow(ctx, admin)
    ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)
    ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "DEV"}, headers=admin)
    rid = ctx.client.post(f"{V1}/executions", json={"flow": "emp", "version": 1, "environment": "DEV"},
                          headers=admin).json()["id"]
    other = login(ctx, "admin@other.com")
    for path in (f"/executions/{rid}", f"/executions/{rid}/errors"):
        assert ctx.client.get(V1 + path, headers=other).status_code == 404
    assert ctx.client.post(f"{V1}/executions/{rid}/retry", json={}, headers=other).status_code == 404
    assert ctx.client.get(f"{V1}/executions", headers=other).json()["items"] == []
    mine = ctx.client.get(f"{V1}/executions", headers=admin).json()["items"]
    assert [r["id"] for r in mine] == [rid] and mine[0]["environment"] == "DEV"


def test_me_exposes_permissions_for_ui(ctx):
    admin = login(ctx)
    _, op = make_user(ctx, admin, "o@acme.com", "Operator", "DEV")
    perms = ctx.client.get(f"{V1}/me", headers=op).json()["permissions"]
    assert {"permission": "flow.execute", "environment": "DEV"} in perms
    assert all(p["environment"] == "DEV" for p in perms)

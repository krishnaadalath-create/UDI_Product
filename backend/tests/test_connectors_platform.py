"""REST / SOAP / SFTP through the real API: secrets handling, test, discover, preview and an executed flow."""
import json
import os

import pytest

from api_fake import FakeApi
from sftp_fake import FakeSftp
from test_api import V1, ctx, login  # noqa: F401  (ctx is a fixture)
from udi.platform.security import looks_secret
from udi.sdk.egress import EgressPolicy, set_policy_for_tests

TOKEN = "TOK-SECRET-VALUE-9f8e7d"
DATA = [{"id": i, "name": f"emp{i}", "dept": {"code": "D" + str(i % 2)}} for i in range(1, 8)]


@pytest.fixture(autouse=True)
def dev_policy():
    set_policy_for_tests(EgressPolicy(allow_loopback=True, require_https=False))
    yield
    set_policy_for_tests(None)


@pytest.fixture
def api():
    def h(r):
        if r.headers.get("authorization") != f"Bearer {TOKEN}":
            return 401, {}, {"error": "unauthorised"}
        off, lim = int(r.query.get("offset", 0)), int(r.query.get("limit", 100))
        return 200, {}, {"data": DATA[off:off + lim]}
    s = FakeApi(h)
    yield s
    s.close()


def test_setting_names_that_look_secret_but_are_configuration_are_allowed_real_secrets_are_not():
    for ok in ("token_url", "api_key_name", "api_key_in", "wss_password_type", "client_id", "host_key_sha256", "auth_type", "base_url", "endpoint_url"):
        assert not looks_secret(ok), ok
    for bad in ("password", "token", "api_key", "client_secret", "private_key", "passphrase", "wss_password", "Authorization_token", "TOKEN"):
        assert looks_secret(bad), bad


def test_connector_types_listing_includes_the_new_connectors_with_their_capabilities(ctx):
    admin = login(ctx)
    types = {t["connector_type"]: t for t in ctx.client.get(f"{V1}/connector-types", headers=admin).json()["items"]}
    assert {"rest", "soap", "sftp"} <= set(types)
    assert "oauth2_client_credentials" in types["rest"]["auth_methods"] and "ws_security_usernametoken" in types["soap"]["auth_methods"]
    assert types["sftp"]["idempotency"] and not types["rest"]["idempotency"] and types["rest"]["can_write"] and types["rest"]["pagination"]


def test_rest_end_to_end_secret_never_exposed_test_discover_preview_and_run(ctx, api):
    admin = login(ctx)
    ctx.client.post(f"{V1}/connections", json={"code": "crm", "name": "CRM", "connector_type": "rest"}, headers=admin)
    ctx.client.post(f"{V1}/connections", json={"code": "files", "name": "Files", "connector_type": "csv"}, headers=admin)
    # a bearer token in plain settings is refused; the same value in 'secrets' is accepted
    bad = ctx.client.put(f"{V1}/connections/crm/environments/DEV", headers=admin, json={"settings": {"base_url": api.base, "token": TOKEN}})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "SECRET_IN_SETTINGS"
    r = ctx.client.put(f"{V1}/connections/crm/environments/DEV", headers=admin, json={
        "settings": {"base_url": api.base, "auth_type": "bearer", "max_retries": "0", "test_path": "/ping"}, "secrets": {"token": TOKEN}})
    assert r.status_code == 200 and r.json()["has_secret"]
    ctx.client.put(f"{V1}/connections/files/environments/DEV", json={"settings": {"base_dir": str(ctx.dev)}}, headers=admin)
    t = ctx.client.post(f"{V1}/connections/crm/test?environment=DEV", headers=admin).json()
    assert t["ok"] is True
    opts = {"records_path": "data", "page_size": 3, "pagination": {"type": "offset"}}
    sch = ctx.client.post(f"{V1}/connections/crm/discover", headers=admin, json={"environment": "DEV", "object": "/employees", "options": opts}).json()
    assert {f["name"] for f in sch["fields"]} == {"id", "name", "dept_code"}
    flow = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "crm", "object": "/employees", "options": opts}},
                      {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"}, {"target": "who", "expr": "upper(name)"}, {"target": "dept", "source": "dept_code"}]}},
                      {"id": "t", "type": "target", "config": {"connection": "files", "object": "crm_out.csv"}}],
            "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    pv = ctx.client.post(f"{V1}/flows/preview", headers=admin, json={"definition": flow, "environment": "DEV", "node": "m", "limit": 5}).json()
    assert [r["who"] for r in pv["rows"]] == ["EMP1", "EMP2", "EMP3", "EMP4", "EMP5"] and pv["rows_in_sample"] == 7
    assert ctx.client.post(f"{V1}/flows", headers=admin, json={"code": "crm_sync", "name": "c", "definition": flow}).status_code == 201
    assert ctx.client.post(f"{V1}/flows/crm_sync/publish", headers=admin).status_code == 200
    ctx.client.post(f"{V1}/flows/crm_sync/versions/1/deployments", json={"environment": "DEV"}, headers=admin)
    run = ctx.client.post(f"{V1}/executions", json={"flow": "crm_sync", "version": 1, "environment": "DEV"}, headers=admin).json()
    assert run["status"] == "SUCCEEDED" and run["targets"]["t"]["records_written"] == 7
    lines = open(os.path.join(ctx.dev, "crm_out.csv")).read().splitlines()
    assert lines[0] == "id,who,dept" and lines[1] == "1,EMP1,D1" and len(lines) == 8
    # the secret token appears in NO response, audit event, or stored row
    blob = json.dumps([ctx.client.get(f"{V1}/connections", headers=admin).json(), ctx.client.get(f"{V1}/audit", headers=admin).json(),
                       pv, sch, run, ctx.client.get(f"{V1}/executions/{run['id']}", headers=admin).json()], default=str)
    assert TOKEN not in blob


def test_rest_wrong_credentials_fail_clearly_without_leaking_the_secret(ctx, api):
    admin = login(ctx)
    ctx.client.post(f"{V1}/connections", json={"code": "crm", "name": "CRM", "connector_type": "rest"}, headers=admin)
    ctx.client.put(f"{V1}/connections/crm/environments/DEV", headers=admin, json={
        "settings": {"base_url": api.base, "auth_type": "bearer", "max_retries": "0"}, "secrets": {"token": "WRONG-TOKEN-abc123"}})
    t = ctx.client.post(f"{V1}/connections/crm/test?environment=DEV", headers=admin).json()
    assert t["ok"] is False and "AUTH_FAILED" in t["message"] and "WRONG-TOKEN-abc123" not in json.dumps(t)
    d = ctx.client.post(f"{V1}/connections/crm/discover", headers=admin, json={"environment": "DEV", "object": "/employees"})
    assert d.status_code == 422 and d.json()["error"]["code"] == "AUTH_FAILED" and "WRONG-TOKEN" not in d.text


def test_production_egress_policy_blocks_a_connection_pointing_at_the_metadata_service(ctx):
    set_policy_for_tests(EgressPolicy())
    admin = login(ctx)
    ctx.client.post(f"{V1}/connections", json={"code": "evil", "name": "e", "connector_type": "rest"}, headers=admin)
    ctx.client.put(f"{V1}/connections/evil/environments/DEV", headers=admin, json={"settings": {"base_url": "https://169.254.169.254/latest/meta-data"}})
    t = ctx.client.post(f"{V1}/connections/evil/test?environment=DEV", headers=admin).json()
    assert t["ok"] is False and "EGRESS_DENIED" in t["message"]
    ctx.client.put(f"{V1}/connections/evil/environments/DEV", headers=admin, json={"settings": {"base_url": "http://127.0.0.1:1"}})
    assert "EGRESS_DENIED" in ctx.client.post(f"{V1}/connections/evil/test?environment=DEV", headers=admin).json()["message"]


def test_sftp_end_to_end_through_the_api_with_pinned_key_and_atomic_publish(ctx, tmp_path):
    admin = login(ctx)
    root = tmp_path / "sftp"
    (root / "in").mkdir(parents=True); (root / "out").mkdir()
    (root / "in" / "emp.csv").write_text("id,name\n" + "".join(f"{i},n{i}\n" for i in range(1, 6)))
    fs = FakeSftp(root)
    try:
        ctx.client.post(f"{V1}/connections", json={"code": "sf_in", "name": "in", "connector_type": "sftp"}, headers=admin)
        ctx.client.post(f"{V1}/connections", json={"code": "sf_out", "name": "out", "connector_type": "sftp"}, headers=admin)
        for code, base in (("sf_in", "/in"), ("sf_out", "/out")):
            r = ctx.client.put(f"{V1}/connections/{code}/environments/DEV", headers=admin, json={
                "settings": {"host": "127.0.0.1", "port": str(fs.port), "username": "svc", "base_dir": base, "host_key_sha256": fs.fingerprint},
                "secrets": {"password": "pw-123"}})
            assert r.status_code == 200, r.text
        assert ctx.client.post(f"{V1}/connections/sf_in/test?environment=DEV", headers=admin).json()["ok"] is True
        sch = ctx.client.post(f"{V1}/connections/sf_in/discover", headers=admin, json={"environment": "DEV", "object": "emp.csv"}).json()
        assert [f["name"] for f in sch["fields"]] == ["id", "name"]
        flow = {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": "sf_in", "object": "emp.csv"}},
                                           {"id": "t", "type": "target", "config": {"connection": "sf_out", "object": "emp_out.csv"}}],
                "edges": [{"source": "s", "target": "t"}]}
        ctx.client.post(f"{V1}/flows", headers=admin, json={"code": "sf_sync", "name": "s", "definition": flow})
        assert ctx.client.post(f"{V1}/flows/sf_sync/publish", headers=admin).status_code == 200
        ctx.client.post(f"{V1}/flows/sf_sync/versions/1/deployments", json={"environment": "DEV"}, headers=admin)
        run = ctx.client.post(f"{V1}/executions", json={"flow": "sf_sync", "version": 1, "environment": "DEV"}, headers=admin).json()
        assert run["status"] == "SUCCEEDED" and run["targets"]["t"]["records_written"] == 5
        assert sorted(os.listdir(root / "out")) == ["emp_out.csv"] and fs.posix_renames == 1
        assert (root / "out" / "emp_out.csv").read_text().count("\n") == 6
        # wrong pinned key => the run fails with a clear security error and the password was never sent
        fs.auth_attempts.clear()
        ctx.client.put(f"{V1}/connections/sf_in/environments/DEV", headers=admin, json={
            "settings": {"host": "127.0.0.1", "port": str(fs.port), "username": "svc", "base_dir": "/in", "host_key_sha256": "SHA256:" + "A" * 43}})
        t = ctx.client.post(f"{V1}/connections/sf_in/test?environment=DEV", headers=admin).json()
        assert t["ok"] is False and "HOST_KEY_MISMATCH" in t["message"] and fs.auth_attempts == []
    finally:
        fs.close()

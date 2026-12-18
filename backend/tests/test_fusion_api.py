"""Fusion through the real API: templates, connection, run, job summary, artifacts, permissions."""
import csv
import io
import json
import zipfile

import pytest

from fusion_sim import FusionSim
from test_api import PW, V1, ctx, login, make_user  # noqa: F401  (ctx is a fixture)
from udi.artifacts import LocalArtifactStore, set_store_for_tests
from udi.sdk.egress import EgressPolicy, set_policy_for_tests

AP = {"kind": "fbdi", "code": "AP_INVOICES", "files": [{"name": "ApInvoicesInterface.csv", "columns": [
    {"name": "INVOICE_ID", "type": "integer", "required": True}, {"name": "INVOICE_NUM", "type": "string", "required": True},
    {"name": "AMOUNT", "type": "number"}]}], "import": {"account": "fin$/payables$/import$", "job_name": "/oracle/apps/ess/x,APXIIMPT"}}


@pytest.fixture(autouse=True)
def infra(tmp_path):
    set_policy_for_tests(EgressPolicy(allow_loopback=True, require_https=False))
    set_store_for_tests(LocalArtifactStore(tmp_path / "artifacts"))
    yield
    set_store_for_tests(None)
    set_policy_for_tests(None)


@pytest.fixture
def sim():
    s = FusionSim()
    yield s
    s.close()


def setup_fusion_flow(ctx, sim, admin, *, plan=None, options=None):
    if plan:
        sim.plan = plan
    with open(ctx.dev / "inv.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerows([["id", "num", "amt"], [1, "A-1", "10.5"], [2, "A-2", "20"], [3, "A-3", "30"]])
    assert ctx.client.post(f"{V1}/fusion/templates", json={"definition": AP}, headers=admin).status_code == 201
    for code, typ in (("files", "csv"), ("erp", "fusion")):
        assert ctx.client.post(f"{V1}/connections", json={"code": code, "name": code, "connector_type": typ}, headers=admin).status_code == 201
    ctx.client.put(f"{V1}/connections/files/environments/DEV", json={"settings": {"base_dir": str(ctx.dev)}}, headers=admin)
    r = ctx.client.put(f"{V1}/connections/erp/environments/DEV", headers=admin, json={
        "settings": {"base_url": sim.base, "auth_type": "basic", "username": "svc", "max_retries": "0"}, "secrets": {"password": "pw"}})
    assert r.status_code == 200, r.text
    flow = {"chunk_size": 2, "nodes": [
        {"id": "s", "type": "source", "config": {"connection": "files", "object": "inv.csv"}},
        {"id": "m", "type": "map", "config": {"mappings": [{"target": "INVOICE_ID", "source": "id"}, {"target": "INVOICE_NUM", "source": "num"}, {"target": "AMOUNT", "source": "amt"}]}},
        {"id": "t", "type": "target", "config": {"connection": "erp", "object": "fbdi:AP_INVOICES@1", "options": {"poll_interval_seconds": 0, **(options or {})}}}],
        "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    assert ctx.client.post(f"{V1}/flows", json={"code": "ap_load", "name": "ap", "definition": flow}, headers=admin).status_code == 201
    assert ctx.client.post(f"{V1}/flows/ap_load/publish", headers=admin).status_code == 200
    ctx.client.post(f"{V1}/flows/ap_load/versions/1/deployments", json={"environment": "DEV"}, headers=admin)
    return flow


def run(ctx, admin):
    return ctx.client.post(f"{V1}/executions", json={"flow": "ap_load", "version": 1, "environment": "DEV"}, headers=admin).json()


# ------------------------------------------------------------------ templates
def test_template_versions_are_immutable_listed_and_validated(ctx):
    admin = login(ctx)
    t = f"{V1}/fusion/templates"
    assert ctx.client.post(t, json={"definition": AP}, headers=admin).json() == {"kind": "fbdi", "code": "AP_INVOICES", "version": 1}
    assert ctx.client.post(t, json={"definition": AP}, headers=admin).json()["version"] == 2  # a new version, never an overwrite
    assert ctx.client.get(t, headers=admin).json()["items"] == [{"kind": "fbdi", "code": "AP_INVOICES", "versions": [1, 2]}]
    got = ctx.client.get(f"{t}/fbdi/AP_INVOICES/1", headers=admin).json()
    assert got["version"] == 1 and got["files"][0]["columns"][0]["name"] == "INVOICE_ID"
    for method in ("put", "delete", "patch"):  # there is no way to change or remove a published version
        assert getattr(ctx.client, method)(f"{t}/fbdi/AP_INVOICES/1", headers=admin).status_code in (404, 405)
    bad = json.loads(json.dumps(AP)); bad["files"][0]["columns"][0]["type"] = "blob"; bad["import"].pop("job_name")
    r = ctx.client.post(t, json={"definition": bad}, headers=admin)
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_TEMPLATE" and len(r.json()["error"]["problems"]) == 2
    assert ctx.client.get(f"{t}/fbdi/AP_INVOICES/9", headers=admin).status_code == 404
    assert ctx.client.get(f"{t}/xlsx/AP_INVOICES/1", headers=admin).status_code == 404
    assert ctx.client.get(f"{t}/fbdi/..%2F..%2Fx/1", headers=admin).status_code == 404


def test_template_permissions_and_organisation_isolation(ctx):
    admin = login(ctx)
    ctx.client.post(f"{V1}/fusion/templates", json={"definition": AP}, headers=admin)
    _, viewer = make_user(ctx, admin, "v@acme.com", "Viewer", "DEV")
    _, designer = make_user(ctx, admin, "d@acme.com", "Designer", "DEV")
    assert ctx.client.get(f"{V1}/fusion/templates", headers=viewer).status_code == 200
    assert ctx.client.post(f"{V1}/fusion/templates", json={"definition": AP}, headers=viewer).status_code == 403
    assert ctx.client.post(f"{V1}/fusion/templates", json={"definition": AP}, headers=designer).status_code == 201
    other = login(ctx, "admin@other.com")
    assert ctx.client.get(f"{V1}/fusion/templates", headers=other).json()["items"] == []
    assert ctx.client.get(f"{V1}/fusion/templates/fbdi/AP_INVOICES/1", headers=other).status_code == 404
    assert ctx.client.post(f"{V1}/fusion/templates", json={"definition": AP}, headers=other).json()["version"] == 1  # own namespace
    assert ctx.client.get(f"{V1}/fusion/templates", headers={}).status_code == 401


# ------------------------------------------------------------------ connection + full run
def test_reserved_setting_names_cannot_be_set_by_users(ctx, sim):
    admin = login(ctx)
    ctx.client.post(f"{V1}/connections", json={"code": "erp", "name": "e", "connector_type": "fusion"}, headers=admin)
    r = ctx.client.put(f"{V1}/connections/erp/environments/DEV", headers=admin, json={"settings": {"base_url": sim.base, "_org_id": "someone-else"}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "RESERVED_SETTING"


def test_connection_test_and_discover_through_the_api(ctx, sim):
    admin = login(ctx)
    ctx.client.post(f"{V1}/fusion/templates", json={"definition": AP}, headers=admin)
    ctx.client.post(f"{V1}/connections", json={"code": "erp", "name": "e", "connector_type": "fusion"}, headers=admin)
    ctx.client.put(f"{V1}/connections/erp/environments/DEV", headers=admin, json={
        "settings": {"base_url": sim.base, "auth_type": "basic", "username": "svc", "max_retries": "0"}, "secrets": {"password": "pw"}})
    assert ctx.client.post(f"{V1}/connections/erp/test?environment=DEV", headers=admin).json()["ok"] is True
    sch = ctx.client.post(f"{V1}/connections/erp/discover", headers=admin, json={"environment": "DEV", "object": "fbdi:AP_INVOICES@1"}).json()
    assert [f["name"] for f in sch["fields"]] == ["INVOICE_ID", "INVOICE_NUM", "AMOUNT"] and sch["fields"][0]["type"] == "integer"
    ctx.client.put(f"{V1}/connections/erp/environments/DEV", headers=admin, json={
        "settings": {"base_url": sim.base, "auth_type": "basic", "username": "svc", "max_retries": "0"}, "secrets": {"password": "WRONG-PW-123"}})
    t = ctx.client.post(f"{V1}/connections/erp/test?environment=DEV", headers=admin).json()
    assert t["ok"] is False and "AUTH_FAILED" in t["message"] and "WRONG-PW-123" not in json.dumps(t)


def test_preview_of_an_fbdi_target_shows_exactly_the_template_columns(ctx, sim):
    admin = login(ctx)
    flow = setup_fusion_flow(ctx, sim, admin)
    flow["nodes"][1]["config"]["mappings"].append({"target": "NOT_IN_TEMPLATE", "const": "x"})  # a stray mapped column
    pv = ctx.client.post(f"{V1}/flows/preview", headers=admin, json={"definition": flow, "environment": "DEV", "node": "t"}).json()
    assert pv["columns"] == ["INVOICE_ID", "INVOICE_NUM", "AMOUNT"] and pv["projected_to_target_columns"] and pv["rows_in_sample"] == 3
    assert "NOT_IN_TEMPLATE" not in pv["rows"][0] and sim.submissions == [] and sim.docs == {}  # a preview submits nothing to Fusion


def test_full_run_summary_artifacts_download_and_who_can_see_what(ctx, sim):
    admin = login(ctx)
    setup_fusion_flow(ctx, sim, admin, plan=lambda sub: (["RUNNING", "WARNING"], "log start\nERROR: supplier ACME-SECRET not found\nend\n"), options={"warning_policy": "succeed"})
    r = run(ctx, admin)
    rid = r["id"]
    assert r["status"] == "SUCCEEDED" and len(sim.submissions) == 1  # warning accepted by policy
    _, operator = make_user(ctx, admin, "op@acme.com", "Operator", "DEV")  # has view_payload
    _, viewer = make_user(ctx, admin, "v@acme.com", "Viewer", "DEV")  # execution.read only
    full = ctx.client.get(f"{V1}/executions/{rid}/fusion", headers=operator).json()["targets"]["t"]
    assert full["kind"] == "fbdi" and full["outcome"] == "warning" and full["status"] == "WARNING" and full["job_id"] == sim.submissions[0]["job_id"]
    assert full["rows"] == 3 and full["phase"] == "completed" and full["error_count"] == 1 and any("ACME-SECRET" in e for e in full["errors"]) and full["errors_hidden"] is False
    thin = ctx.client.get(f"{V1}/executions/{rid}/fusion", headers=viewer).json()["targets"]["t"]
    assert thin["error_count"] == 1 and thin["errors"] == [] and thin["errors_hidden"] is True and thin["job_id"] == full["job_id"]  # counts yes, content no
    names = [a["name"] for a in ctx.client.get(f"{V1}/executions/{rid}/artifacts", headers=viewer).json()["items"]]
    assert any(n.endswith(".zip") for n in names) and "t/fusion-result.json" in names and not any("spool" in n for n in names)
    zname = next(n for n in names if n.endswith(".zip"))
    assert ctx.client.get(f"{V1}/executions/{rid}/artifacts/{zname}", headers=viewer).status_code == 403  # content needs view_payload
    d = ctx.client.get(f"{V1}/executions/{rid}/artifacts/{zname}", headers=operator)
    assert d.status_code == 200 and d.content == sim.submissions[0]["zip"]
    assert d.headers["content-disposition"].startswith("attachment") and d.headers["x-content-type-options"] == "nosniff" and d.headers["cache-control"] == "no-store"
    rows = list(csv.reader(io.StringIO(zipfile.ZipFile(io.BytesIO(d.content)).read("ApInvoicesInterface.csv").decode())))
    assert rows == [["1", "A-1", "10.5"], ["2", "A-2", "20"], ["3", "A-3", "30"]]
    acts = [e for e in ctx.client.get(f"{V1}/audit", headers=admin).json()["items"] if e["action"] == "execution.artifact_download"]
    assert len(acts) == 1 and acts[0]["detail"]["artifact"] == zname  # who downloaded what is audited


def test_failed_import_is_visible_in_the_summary_and_the_run_status(ctx, sim):
    admin = login(ctx)
    setup_fusion_flow(ctx, sim, admin, plan=lambda sub: (["ERROR"], "ERROR: ORA-01400 cannot insert NULL\n"))
    r = run(ctx, admin)
    assert r["status"] == "FAILED" and "ended with status ERROR" in r["targets"]["t"]["error"] and "ORA-01400" not in json.dumps(r)
    s = ctx.client.get(f"{V1}/executions/{r['id']}/fusion", headers=admin).json()["targets"]["t"]
    assert s["outcome"] == "failed" and s["reason"] == "status" and s["error_count"] == 1
    again = ctx.client.post(f"{V1}/executions/{r['id']}/retry", json={}, headers=admin)
    assert again.status_code == 202 and again.json()["targets"]["t"]["status"] == "FAILED" and len(sim.submissions) == 1  # retry never resubmits


def test_artifact_access_is_environment_and_organisation_scoped_and_path_safe(ctx, sim):
    admin = login(ctx)
    setup_fusion_flow(ctx, sim, admin)
    rid = run(ctx, admin)["id"]
    _, op_test = make_user(ctx, admin, "o2@acme.com", "Operator", "TEST")  # no access to DEV runs
    other = login(ctx, "admin@other.com")
    for h in (op_test, other):
        for path in (f"/executions/{rid}/artifacts", f"/executions/{rid}/artifacts/t/fusion-result.json", f"/executions/{rid}/fusion"):
            assert ctx.client.get(V1 + path, headers=h).status_code in (403, 404), path
    for evil in ("../../../etc/passwd", "t/../../x", "%2e%2e/%2e%2e/secret", "t/spool/../fusion-state.json/..", "/etc/passwd", "t/fusion-result.json%00"):
        r = ctx.client.get(f"{V1}/executions/{rid}/artifacts/{evil}", headers=admin)
        assert r.status_code in (404, 422), (evil, r.status_code)
    assert ctx.client.get(f"{V1}/executions/does-not-exist/artifacts", headers=admin).status_code == 404
    assert ctx.client.get(f"{V1}/executions/{rid}/artifacts/t/nope.json", headers=admin).status_code == 404
    assert ctx.client.get(f"{V1}/executions/{rid}/artifacts").status_code == 401

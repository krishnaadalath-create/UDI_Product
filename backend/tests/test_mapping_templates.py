"""Mapping templates through the real API, and through a real flow execution."""
import copy

from sqlalchemy.orm import Session

from test_api import FLOW, V1, ctx, login, make_user, read, setup_flow  # noqa: F401
from udi.platform import models as m

MAPS = [{"target": "id", "source": "id"}, {"target": "NAME", "expr": "upper(name)"}, {"target": "src", "const": "hr"}]


def mk(c, h, code="emp-basic", mappings=None, **kw):
    return c.client.post(f"{V1}/mapping-templates", json={"code": code, "name": "Employee basics", "mappings": MAPS if mappings is None else mappings, **kw}, headers=h)


def test_create_validate_and_list(ctx):
    admin = login(ctx)
    r = mk(ctx, admin)
    assert r.status_code == 201
    t = r.json()
    assert t["latest_version"] == 1 and t["mapping_count"] == 3 and t["requires_fields"] == ["id", "name"] and t["used_by"] == 0
    assert mk(ctx, admin).status_code == 409
    assert mk(ctx, admin, code="Bad Code").status_code == 422
    bad = mk(ctx, admin, code="bad-one", mappings=[{"target": "a", "expr": "upper("}, {"target": "a", "source": "x"}, {"target": "b"}, {"target": "c", "source": "x", "const": 1},
                                                  {"target": "d", "expr": "__import__('os')"}, {"target": "e", "const": [1]}])
    assert bad.status_code == 422
    probs = bad.json()["error"].get("problems") or bad.json()["error"]["message"]
    text = " ".join(probs) if isinstance(probs, list) else probs
    assert "syntax error" in text and "more than once" in text and "exactly one" in text
    assert mk(ctx, admin, code="empty", mappings=[]).status_code == 422
    assert [x["code"] for x in ctx.client.get(f"{V1}/mapping-templates", headers=admin).json()["items"]] == ["emp-basic"]


def test_versions_are_immutable_numbered_and_diffed(ctx):
    admin = login(ctx)
    mk(ctx, admin)
    v2 = [*MAPS[:2], {"target": "dept", "source": "dept"}]
    r = ctx.client.post(f"{V1}/mapping-templates/emp-basic/versions", json={"mappings": v2, "notes": "drop src, add dept"}, headers=admin)
    assert r.status_code == 201 and r.json()["latest_version"] == 2
    d = r.json()["versions"][1]["diff"]
    assert d == {"added": ["dept"], "removed": ["src"], "changed": []}
    same = ctx.client.post(f"{V1}/mapping-templates/emp-basic/versions", json={"mappings": v2}, headers=admin)
    assert same.status_code == 409 and same.json()["error"]["code"] == "NO_CHANGE"
    got = ctx.client.get(f"{V1}/mapping-templates/emp-basic", headers=admin).json()
    assert got["versions"][0]["mappings"] == MAPS  # v1 is untouched
    with Session(ctx.eng) as s:  # the ORM refuses to rewrite or delete a version
        v = s.query(m.MappingTemplateVersion).first()
        v.notes = "tampered"
        try:
            s.commit()
            raise AssertionError("expected ImmutableError")
        except m.ImmutableError:
            s.rollback()


def test_permissions_and_tenant_isolation(ctx):
    admin = login(ctx)
    mk(ctx, admin)
    _, viewer = make_user(ctx, admin, "vi@acme.com", "Viewer")
    _, designer = make_user(ctx, admin, "dana@acme.com", "Designer")
    assert ctx.client.get(f"{V1}/mapping-templates", headers=viewer).status_code == 200
    assert mk(ctx, viewer, code="nope-x").status_code == 403
    assert ctx.client.post(f"{V1}/mapping-templates/emp-basic/archive", headers=viewer).status_code == 403
    assert mk(ctx, designer, code="by-dana").status_code == 201
    other = login(ctx, "admin@other.com")
    assert ctx.client.get(f"{V1}/mapping-templates", headers=other).json()["items"] == []
    assert ctx.client.get(f"{V1}/mapping-templates/emp-basic", headers=other).status_code == 404
    assert mk(ctx, other).status_code == 201  # the same code is free in another organisation


def test_sample_test_runs_the_real_map_operator_and_reports_rejects(ctx):
    admin = login(ctx)
    rows = [{"id": "1", "name": "ann"}, {"id": "2"}]  # second row lacks "name"
    r = ctx.client.post(f"{V1}/mapping-templates/test", json={"mappings": MAPS, "rows": rows}, headers=admin)
    assert r.status_code == 200
    j = r.json()
    assert j["output"] == [{"id": "1", "NAME": "ANN", "src": "hr"}] and j["rows_in"] == 2 and j["rows_out"] == 1
    assert "unknown field 'name'" in j["rejected"][0]["message"] and j["rejected"][0]["input"] == {"id": "2"}
    keep = ctx.client.post(f"{V1}/mapping-templates/test", json={"mappings": MAPS[:1], "keep_unmapped": True, "rows": rows[:1]}, headers=admin).json()
    assert keep["output"] == [{"id": "1", "name": "ann"}]
    assert ctx.client.post(f"{V1}/mapping-templates/test", json={"mappings": MAPS, "rows": [{}] * 51}, headers=admin).status_code == 422


def flow_with_template(ref, mappings):
    f = copy.deepcopy(FLOW)
    node = next(n for n in f["nodes"] if n["id"] == "m")
    node["config"] = {"mappings": mappings, **({"template_ref": ref} if ref else {})}
    return f


def test_a_flow_built_from_a_template_runs_and_publish_records_provenance(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    mk(ctx, admin, mappings=[{"target": "id", "source": "id"}, {"target": "NAME", "expr": "upper(name)"}])
    ref = {"code": "emp-basic", "version": 1}
    tpl = ctx.client.get(f"{V1}/mapping-templates/emp-basic", headers=admin).json()["versions"][0]["mappings"]
    assert ctx.client.put(f"{V1}/flows/emp/draft", json={"definition": flow_with_template(ref, tpl)}, headers=admin).status_code == 200
    assert ctx.client.post(f"{V1}/flows/emp/publish", headers=admin).status_code == 200
    for e in ("DEV",):
        assert ctx.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": e}, headers=admin).status_code == 201
    run = ctx.client.post(f"{V1}/executions", json={"flow": "emp", "version": 1, "environment": "DEV"}, headers=admin).json()
    assert run["status"] == "SUCCEEDED"
    assert [x["NAME"] for x in read(ctx.dev, "out.csv")] == ["ANN", "BOB"]
    pub = [a for a in ctx.client.get(f"{V1}/audit?action=flow.publish", headers=admin).json()["items"]][0]
    assert pub["detail"]["templates"] == [{"node": "m", "template": "emp-basic", "version": 1, "modified": False}]
    usage = ctx.client.get(f"{V1}/mapping-templates/emp-basic", headers=admin).json()
    assert usage["used_by"] == 1 and usage["usage"][0] == {"flow": "emp", "flow_version": 1, "flow_status": "PUBLISHED", "node": "m", "template_version": 1}


def test_editing_a_node_after_applying_is_recorded_as_modified_and_templates_never_change_published_flows(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    mk(ctx, admin, mappings=[{"target": "id", "source": "id"}])
    edited = [{"target": "id", "source": "id"}, {"target": "extra", "const": "x"}]
    ctx.client.put(f"{V1}/flows/emp/draft", json={"definition": flow_with_template({"code": "emp-basic", "version": 1}, edited)}, headers=admin)
    ctx.client.post(f"{V1}/flows/emp/publish", headers=admin)
    pub = ctx.client.get(f"{V1}/audit?action=flow.publish", headers=admin).json()["items"][0]
    assert pub["detail"]["templates"][0]["modified"] is True
    before = ctx.client.get(f"{V1}/flows/emp/versions", headers=admin).json()["items"][0]["definition"]
    ctx.client.post(f"{V1}/mapping-templates/emp-basic/versions", json={"mappings": [{"target": "zzz", "const": 1}]}, headers=admin)
    ctx.client.post(f"{V1}/mapping-templates/emp-basic/archive", headers=admin)
    assert ctx.client.get(f"{V1}/flows/emp/versions", headers=admin).json()["items"][0]["definition"] == before  # copy semantics


def test_unknown_template_references_are_refused_when_saving_and_publishing(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    for ref in ({"code": "ghost", "version": 1}, {"code": "emp-basic", "version": 9}, {"code": 5, "version": "x"}):
        mk(ctx, admin, code="emp-basic") if ref["code"] == "emp-basic" else None
        r = ctx.client.put(f"{V1}/flows/emp/draft", json={"definition": flow_with_template(ref, MAPS)}, headers=admin)
        assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_TEMPLATE"


def test_export_import_round_trip_and_archiving(ctx):
    admin = login(ctx)
    mk(ctx, admin)
    doc = ctx.client.get(f"{V1}/mapping-templates/emp-basic/versions/1/export", headers=admin).json()
    assert doc["format"] == "udi-mapping-template/1" and doc["mappings"] == MAPS
    imp = ctx.client.post(f"{V1}/mapping-templates/import", json={"document": doc, "code": "emp-copy"}, headers=admin)
    assert imp.status_code == 201 and imp.json()["versions"][0]["checksum"] == doc["checksum"]
    assert ctx.client.post(f"{V1}/mapping-templates/import", json={"document": doc}, headers=admin).status_code == 409  # same code
    assert ctx.client.post(f"{V1}/mapping-templates/import", json={"document": {"format": "other"}}, headers=admin).status_code == 422
    assert ctx.client.post(f"{V1}/mapping-templates/import", json={"document": {**doc, "mappings": [{"target": "x", "expr": "os.system('x')"}]}, "code": "evil-x"}, headers=admin).status_code == 422
    ctx.client.post(f"{V1}/mapping-templates/emp-copy/archive", headers=admin)
    assert [x["code"] for x in ctx.client.get(f"{V1}/mapping-templates", headers=admin).json()["items"]] == ["emp-basic"]
    assert len(ctx.client.get(f"{V1}/mapping-templates?include_archived=true", headers=admin).json()["items"]) == 2
    acts = {a["action"] for a in ctx.client.get(f"{V1}/audit", headers=admin).json()["items"]}
    assert {"template.create", "template.import", "template.archive", "template.export"} <= acts

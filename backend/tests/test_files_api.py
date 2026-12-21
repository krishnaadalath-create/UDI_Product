"""File upload and management through the real API, plus the managed_files connector inside real flows."""
import csv
import hashlib
import io
import json
import zipfile
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from test_api import PW, V1, ctx, login, make_user  # noqa: F401,F811
from test_files_detect import FakeClamd
from udi.api.app import Settings, create_app
from udi.artifacts import LocalArtifactStore, set_store_for_tests
from udi.files import scan as S
from udi.files import service as fsvc
from udi.platform import models as m

CSV = "id,name,salary\n1,Ann,5000.5\n2,Bob,\n3,Cy,4100\n"


@pytest.fixture
def fx(ctx, tmp_path):  # noqa: F811
    store = LocalArtifactStore(tmp_path / "art")
    set_store_for_tests(store)
    ctx.store, ctx.admin = store, login(ctx)
    yield ctx
    set_store_for_tests(None)


def app_with(fx, **kw):
    return TestClient(create_app(Settings(database_url=fx.url, jwt_secret="x" * 40, secrets=fx.secrets, login_attempts_per_minute=50, inline_worker=True, **kw)),
                      raise_server_exceptions=False)


def token(client):
    return {"Authorization": "Bearer " + client.post(f"{V1}/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]}


def up(fx, name="employees.csv", data=CSV, env="DEV", headers=None, client=None, **form):
    raw = data.encode() if isinstance(data, str) else data
    return (client or fx.client).post(f"{V1}/files", data={"environment": env, **form}, files={"file": (name, raw, "application/octet-stream")}, headers=headers or fx.admin)


def code(r):
    return r.json().get("error", {}).get("code")


def stored_keys(fx):
    return sorted(a.path for a in fx.store.list("uploads"))


# ---------------------------------------------------------------- upload and metadata
def test_upload_records_every_piece_of_metadata_the_requirements_name(fx):
    r = up(fx, description="  month end  ")
    assert r.status_code == 201, r.text
    f = r.json()
    assert (f["name"], f["file_type"], f["size_bytes"], f["status"], f["scan_status"], f["environment"], f["version"]) == ("employees.csv", "csv", len(CSV), "READY", "not_scanned", "DEV", 1)
    assert f["sha256"] == hashlib.sha256(CSV.encode()).hexdigest() and f["uploaded_by"] == "admin@acme.com" and f["description"] == "month end"
    assert f["retention_days"] == 90 and datetime.fromisoformat(f["expires_at"]) - datetime.fromisoformat(f["uploaded_at"]) == timedelta(days=90)
    d = f["detected"]
    assert (d["encoding"], d["delimiter"], d["has_header"], d["row_count"]) == ("utf-8", ",", True, 3)
    assert [(c["name"], c["type"], c["nullable"]) for c in d["columns"]] == [("id", "integer", False), ("name", "string", False), ("salary", "number", True)]
    key = stored_keys(fx)[0]  # the stored object reference is generated from ids: the client's name never reaches a path
    assert key.startswith("uploads/") and key.endswith("/data") and "employees" not in key and f["id"] in key
    assert fx.store.get(key) == CSV.encode()
    acts = {a["action"]: a["detail"] for a in fx.client.get(f"{V1}/audit?limit=20", headers=fx.admin).json()["items"]}
    assert acts["file.upload"]["sha256"] == f["sha256"] and CSV not in json.dumps(acts)  # the audit never holds the content


def test_the_same_name_becomes_versions_and_listing_filters_sorts_and_pages(fx):
    for i in range(4, 6):
        up(fx, "employees.csv", CSV + f"{i},x,1\n")
    up(fx, "zebra.json", json.dumps([{"a": 1}]))
    up(fx, "alpha.csv", "a,b\n1,2\n", env="TEST")
    lst = fx.client.get(f"{V1}/files", headers=fx.admin).json()
    assert lst["total"] == 4 and lst["items"][0]["name"] == "alpha.csv"  # newest first by default
    assert [(f["name"], f["version"]) for f in lst["items"] if f["name"] == "employees.csv"] == [("employees.csv", 2), ("employees.csv", 1)]

    def q(s):
        return [f["name"] for f in fx.client.get(f"{V1}/files?{s}", headers=fx.admin).json()["items"]]
    assert q("environment=TEST") == ["alpha.csv"] and q("type=json") == ["zebra.json"] and q("q=ALPHA") == ["alpha.csv"]
    assert q("status=READY&environment=DEV&sort=name&order=asc") == ["employees.csv", "employees.csv", "zebra.json"]
    assert q("sort=size&order=desc")[0] == "employees.csv"
    page = fx.client.get(f"{V1}/files?limit=2&offset=1&sort=name&order=asc", headers=fx.admin).json()
    assert page["total"] == 4 and [f["name"] for f in page["items"]] == ["employees.csv", "employees.csv"]
    assert fx.client.get(f"{V1}/files?sort=password", headers=fx.admin).status_code == 422
    assert q("q=%25") == []  # a LIKE wildcard in the search is not a wildcard


def test_settings_endpoint_tells_the_ui_the_limits(fx):
    s = fx.client.get(f"{V1}/files/settings", headers=fx.admin).json()
    assert s["max_mb"] == 200 and "xlsx" in s["allowed_extensions"] and s["scanner"] == "none" and s["scan_required"] is False and s["retention_default_days"] == 90


# ---------------------------------------------------------------- rejections: nothing hostile is ever stored
def test_hostile_and_malformed_uploads_are_refused_and_nothing_is_stored(fx):
    macro = io.BytesIO()
    with zipfile.ZipFile(macro, "w") as z:
        z.writestr("[Content_Types].xml", "<x/>")
        z.writestr("xl/workbook.xml", "<w/>")
        z.writestr("xl/vbaProject.bin", "x")
    xxe = '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY f SYSTEM "file:///etc/passwd">]><r><x>&f;</x><x>y</x></r>'
    cases = [("run.exe", b"MZ\x90", 415, "FILE_UNSUPPORTED_TYPE"), ("a.csv.exe", b"a,b\n1,2\n", 415, "FILE_UNSUPPORTED_TYPE"), ("legacy.xls", b"x", 415, "FILE_UNSUPPORTED_TYPE"),
             ("page.csv", b"<!DOCTYPE html><script>alert(1)</script>", 422, "FILE_BAD_CONTENT"), ("img.csv", b"\x89PNG\r\n\x1a\n", 422, "FILE_BAD_CONTENT"),
             ("empty.csv", b"", 422, "FILE_EMPTY"), ("m.xlsx", macro.getvalue(), 422, "FILE_MACROS"), ("bad.json", b'{"a": [1,', 422, "FILE_BAD_JSON"),
             ("xxe.xml", xxe.encode(), 422, "FILE_FORBIDDEN_XML"), ("bin.csv", b"\x00\x01\x02" * 400 + b"\xff", 422, "FILE_BINARY"), ("fake.xlsx", b"hello", 422, "FILE_BAD_CONTENT")]
    for name, data, status, c in cases:
        r = up(fx, name, data)
        assert (r.status_code, code(r)) == (status, c), (name, r.text)
    assert stored_keys(fx) == [] and fx.client.get(f"{V1}/files", headers=fx.admin).json()["total"] == 0
    rejected = fx.client.get(f"{V1}/audit?action=file.rejected&limit=50", headers=fx.admin).json()["items"]
    assert len(rejected) == len(cases) and all(set(a["detail"]) == {"reason"} for a in rejected)  # the reason code only: not the content, not the client's file name


def test_size_limit_is_enforced_before_the_body_is_read_and_a_missing_length_is_refused(fx):
    small = app_with(fx, files=fsvc.FileSettings(max_bytes=1 << 20))
    h = token(small)
    big = "a,b\n" + "1,2\n" * (400 * 1024)  # ~1.6 MB
    r = up(fx, "big.csv", big, client=small, headers=h)
    assert r.status_code == 413 and code(r) == "TOO_LARGE" and stored_keys(fx) == []
    assert up(fx, "ok.csv", "a,b\n1,2\n", client=small, headers=h).status_code == 201
    boundary = "XBOUNDARY"
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="environment"\r\n\r\nDEV\r\n--{boundary}\r\n'
            f'Content-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\na,b\n1,2\n\r\n--{boundary}--\r\n').encode()
    chunked = small.post(f"{V1}/files", content=(c for c in [body[:50], body[50:]]), headers={**h, "Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert chunked.status_code == 411 and code(chunked) == "LENGTH_REQUIRED"  # unbounded streaming is not accepted


def test_upload_rate_limit_and_bad_form_fields(fx):
    app = app_with(fx, uploads_per_minute=2)
    h = token(app)
    assert [up(fx, f"f{i}.csv", "a,b\n1,2\n", client=app, headers=h).status_code for i in range(3)] == [201, 201, 429]
    assert code(up(fx, "x.csv", CSV, options="[1,2]")) == "INVALID_OPTIONS" and up(fx, "x.csv", CSV, retention_days=0).status_code == 422
    assert up(fx, "x.csv", CSV, env="NOPE").status_code == 404 and up(fx, "x.csv", CSV, retention_days=99999).status_code == 422


# ---------------------------------------------------------------- download and preview
def test_download_is_byte_exact_integrity_checked_and_cannot_be_rendered_by_a_browser(fx):
    name = 'we"ird é.csv'
    f = up(fx, name, CSV).json()
    r = fx.client.get(f"{V1}/files/{f['id']}/download", headers=fx.admin)
    assert r.status_code == 200 and r.content == CSV.encode()
    h = r.headers
    assert h["content-type"] == "application/octet-stream" and h["x-content-type-options"] == "nosniff" and "sandbox" in h["content-security-policy"] and h["cache-control"] == "no-store"
    cd = h["content-disposition"]
    assert cd.startswith("attachment; filename=") and "UTF-8''" in cd and cd.count('"') == 2  # the quote in the name cannot break out of the header
    assert h["x-udi-sha256"] == f["sha256"]
    path = fx.store._p(stored_keys(fx)[0])
    path.write_bytes(CSV.encode().replace(b"Ann", b"Eve"))  # someone alters the stored bytes
    bad = fx.client.get(f"{V1}/files/{f['id']}/download", headers=fx.admin)
    assert bad.status_code == 502 and code(bad) == "INTEGRITY" and b"Eve" not in bad.content  # refused BEFORE any byte is sent
    assert fx.client.get(f"{V1}/files/{f['id']}/preview", headers=fx.admin).status_code == 503


def test_preview_shows_typed_rows_with_the_current_options(fx):
    f = up(fx, "p.csv", "id;when\n1;2026-01-31\n2;\n").json()
    pv = fx.client.get(f"{V1}/files/{f['id']}/preview?rows=1", headers=fx.admin).json()
    assert pv["columns"] == ["id", "when"] and pv["rows"] == [{"id": "1", "when": "2026-01-31"}] and pv["truncated"] is True
    x = Workbook()
    ws = x.active
    ws.append(["d", "v"])
    ws.append([datetime(2026, 1, 2, 3, 4), 1.5])
    buf = io.BytesIO()
    x.save(buf)
    f2 = up(fx, "w.xlsx", buf.getvalue()).json()
    assert fx.client.get(f"{V1}/files/{f2['id']}/preview", headers=fx.admin).json()["rows"] == [{"d": "2026-01-02T03:04:00", "v": 1.5}]  # JSON-safe


def test_permissions_are_environment_scoped_and_other_organisations_cannot_see_files(fx):
    f = up(fx).json()
    _, des = make_user(fx, fx.admin, "dana@acme.com", "Designer")
    _, op = make_user(fx, fx.admin, "ops@acme.com", "Operator")
    _, view = make_user(fx, fx.admin, "vic@acme.com", "Viewer")
    _, test_only = make_user(fx, fx.admin, "t@acme.com", "Operator", env="TEST")

    def g(p, h):
        return fx.client.get(f"{V1}{p}", headers=h).status_code
    assert g(f"/files/{f['id']}", view) == 200 and g(f"/files/{f['id']}/download", view) == 403 and g(f"/files/{f['id']}/preview", view) == 403
    assert g(f"/files/{f['id']}/download", des) == 403 and g(f"/files/{f['id']}/preview", des) == 200  # Designers preview, Operators download
    assert g(f"/files/{f['id']}/download", op) == 200 and g(f"/files/{f['id']}/preview", op) == 403
    assert up(fx, "v.csv", CSV, headers=view).status_code == 403 and up(fx, "d.csv", CSV, headers=des).status_code == 201
    assert fx.client.delete(f"{V1}/files/{f['id']}", headers=des).status_code == 403 and fx.client.delete(f"{V1}/files/{f['id']}", headers=op).status_code == 403
    assert up(fx, "t.csv", CSV, env="DEV", headers=test_only).status_code == 403 and up(fx, "t.csv", CSV, env="TEST", headers=test_only).status_code == 201
    assert [x["environment"] for x in fx.client.get(f"{V1}/files", headers=test_only).json()["items"]] == ["TEST"]  # DEV files are invisible to a TEST-only user
    assert g(f"/files/{f['id']}", test_only) == 403
    other = login(fx, "admin@other.com")
    assert g(f"/files/{f['id']}", other) == 404 and fx.client.get(f"{V1}/files", headers=other).json()["total"] == 0
    assert fx.client.delete(f"{V1}/files/{f['id']}", headers=other).status_code == 404
    assert fx.client.get(f"{V1}/files").status_code == 401


# ---------------------------------------------------------------- overrides, deletion, retention
def test_reading_options_can_be_overridden_and_a_faulty_header_needs_review(fx):
    f = up(fx, "dup.csv", "id,name,name\n1,a,b\n2,c,d\n").json()
    assert f["status"] == "NEEDS_REVIEW" and f["problems"] == ["duplicate column names: name"]
    fixed = fx.client.patch(f"{V1}/files/{f['id']}", json={"options": {"has_header": False}}, headers=fx.admin).json()
    assert fixed["status"] == "READY" and [c["name"] for c in fixed["detected"]["columns"]] == ["column_1", "column_2", "column_3"] and fixed["options"] == {"has_header": False}
    sc = up(fx, "semi.csv", "a;b\n1;2\n3;4\n").json()
    wrong = fx.client.patch(f"{V1}/files/{sc['id']}", json={"options": {"delimiter": ","}}, headers=fx.admin).json()
    assert [c["name"] for c in wrong["detected"]["columns"]] == ["a;b"]  # the override is honoured, even when it is a bad idea
    for bad in ({"delimiter": ";;"}, {"encoding": "klingon"}, {"has_header": "yes"}, {"null_tokens": ["x"] * 30}, {"password": "x"}, {"file_type": "xml"}):
        assert fx.client.patch(f"{V1}/files/{sc['id']}", json={"options": bad}, headers=fx.admin).status_code == 422, bad
    upd = fx.client.patch(f"{V1}/files/{sc['id']}", json={"description": "d", "retention_days": 7}, headers=fx.admin).json()
    assert upd["retention_days"] == 7 and upd["description"] == "d"
    assert datetime.fromisoformat(upd["expires_at"]) - datetime.fromisoformat(upd["uploaded_at"]) == timedelta(days=7)


def test_deleting_removes_the_bytes_keeps_the_record_and_blocks_use(fx):
    f = up(fx).json()
    key = stored_keys(fx)[0]
    r = fx.client.delete(f"{V1}/files/{f['id']}", headers=fx.admin)
    assert r.status_code == 200 and r.json()["status"] == "DELETED" and not fx.store.exists(key)
    assert fx.client.get(f"{V1}/files", headers=fx.admin).json()["total"] == 0
    assert fx.client.get(f"{V1}/files?include_deleted=true", headers=fx.admin).json()["items"][0]["status"] == "DELETED"
    assert fx.client.get(f"{V1}/files/{f['id']}/download", headers=fx.admin).status_code == 409
    assert fx.client.delete(f"{V1}/files/{f['id']}", headers=fx.admin).status_code == 409
    assert "file.delete" in [a["action"] for a in fx.client.get(f"{V1}/audit?limit=20", headers=fx.admin).json()["items"]]


def test_retention_expires_files_automatically(fx):
    from udi.jobs import MemoryQueue
    from udi.scheduling.service import Scheduler
    old, keep = up(fx, "old.csv", CSV, retention_days=1).json(), up(fx, "keep.csv", CSV).json()
    with fx.eng.begin() as c:
        c.execute(text("update managed_files set expires_at=:t where id=:i"), {"t": datetime.utcnow() - timedelta(minutes=1), "i": old["id"]})
    Scheduler(fx.eng, MemoryQueue(), fx.secrets).tick()  # housekeeping runs on every scheduler tick
    got = {f["name"]: f for f in fx.client.get(f"{V1}/files?include_deleted=true", headers=fx.admin).json()["items"]}
    assert got["old.csv"]["status"] == "EXPIRED" and got["keep.csv"]["status"] == "READY"
    assert len(stored_keys(fx)) == 1 and keep["id"] in stored_keys(fx)[0]


# ---------------------------------------------------------------- malware scanning
def test_infected_files_are_refused_and_with_scanning_required_an_unverified_file_is_quarantined(fx):
    clam = FakeClamd()
    try:
        app = app_with(fx, files=fsvc.FileSettings(scanner=S.ClamdScanner("127.0.0.1", clam.port), scan_required=True))
        h = token(app)
        clean = up(fx, "ok.csv", CSV, client=app, headers=h).json()
        assert clean["status"] == "READY" and clean["scan_status"] == "clean"
        evil = up(fx, "evil.csv", "a,b\nEICAR,1\n", client=app, headers=h)
        assert evil.status_code == 422 and code(evil) == "FILE_MALWARE" and "Eicar" in evil.json()["error"]["message"] and len(stored_keys(fx)) == 1  # not stored
    finally:
        clam.close()
    down = app_with(fx, files=fsvc.FileSettings(scanner=S.ClamdScanner("127.0.0.1", clam.port, timeout=1), scan_required=True))
    q = up(fx, "unverified.csv", CSV, client=down, headers=token(down)).json()
    assert q["status"] == "QUARANTINED" and q["scan_status"] == "not_verified"  # fail closed
    assert fx.client.get(f"{V1}/files/{q['id']}/download", headers=fx.admin).status_code == 409
    assert fx.client.get(f"{V1}/files/{q['id']}/preview", headers=fx.admin).status_code == 409
    clam2 = FakeClamd()
    try:
        back = app_with(fx, files=fsvc.FileSettings(scanner=S.ClamdScanner("127.0.0.1", clam2.port), scan_required=True))
        r = back.post(f"{V1}/files/{q['id']}/rescan", headers=token(back)).json()
        assert r["status"] == "READY" and r["scan_status"] == "clean"  # the scanner is back: the file is released
    finally:
        clam2.close()
    lenient_app = app_with(fx, files=fsvc.FileSettings(scanner=S.ClamdScanner("127.0.0.1", 1, timeout=1)))
    lenient = up(fx, "lenient.csv", CSV, client=lenient_app, headers=token(lenient_app))
    assert lenient.status_code == 201 and lenient.json()["status"] == "READY" and lenient.json()["scan_status"] == "scan_failed"  # not required: accepted, visibly unscanned


# ---------------------------------------------------------------- the connector, inside real flows
def make_flow(fx, source_obj="employees.csv", code_="ingest"):
    c = fx.client
    assert c.post(f"{V1}/connections", json={"code": "uploads", "name": "Uploads", "connector_type": "managed_files"}, headers=fx.admin).status_code == 201
    assert c.put(f"{V1}/connections/uploads/environments/DEV", json={"settings": {}}, headers=fx.admin).status_code == 200
    assert c.post(f"{V1}/connections", json={"code": "out", "name": "Out", "connector_type": "csv"}, headers=fx.admin).status_code == 201
    assert c.put(f"{V1}/connections/out/environments/DEV", json={"settings": {"base_dir": str(fx.dev)}}, headers=fx.admin).status_code == 200
    publish_flow(fx, code_, source_obj)


def flow_def(source_obj):
    return {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": "uploads", "object": source_obj}},
                                       {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"}, {"target": "who", "expr": "upper(name)"}, {"target": "pay", "source": "salary"}]}},
                                       {"id": "t", "type": "target", "config": {"connection": "out", "object": "out.csv"}}], "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}


def publish_flow(fx, code_, source_obj):
    c = fx.client
    assert c.post(f"{V1}/flows", json={"code": code_, "name": code_, "definition": flow_def(source_obj)}, headers=fx.admin).status_code == 201
    assert c.post(f"{V1}/flows/{code_}/publish", headers=fx.admin).status_code == 200
    assert c.post(f"{V1}/flows/{code_}/versions/1/deployments", json={"environment": "DEV"}, headers=fx.admin).status_code == 201


def run(fx, code_="ingest"):
    return fx.client.post(f"{V1}/executions", json={"flow": code_, "version": 1, "environment": "DEV"}, headers=fx.admin).json()


def out_rows(fx):
    with open(fx.dev / "out.csv", newline="") as f:
        return list(csv.DictReader(f))


def test_an_uploaded_file_feeds_a_real_flow_and_nulls_survive(fx):
    up(fx)
    make_flow(fx)
    sch = fx.client.post(f"{V1}/connections/uploads/discover", json={"environment": "DEV", "object": "employees.csv"}, headers=fx.admin).json()
    assert [(x["name"], x["type"], x["nullable"]) for x in sch["fields"]] == [("id", "integer", False), ("name", "string", False), ("salary", "number", True)]
    r = run(fx)
    assert r["status"] == "SUCCEEDED" and r["targets"]["t"]["records_written"] == 3
    assert out_rows(fx) == [{"id": "1", "who": "ANN", "pay": "5000.5"}, {"id": "2", "who": "BOB", "pay": ""}, {"id": "3", "who": "CY", "pay": "4100"}]


def test_a_name_means_the_latest_upload_and_hash_id_means_exactly_that_file(fx):
    from udi.connectors.managed_files_connector import ManagedFilesConnector
    from udi.files import catalog
    from udi.sdk import ConnectionConfig
    first = up(fx, "employees.csv", CSV).json()
    make_flow(fx)
    assert run(fx)["targets"]["t"]["records_written"] == 3
    up(fx, "employees.csv", CSV + "4,Dee,1\n5,Eve,2\n")  # a newer upload with the same name
    assert run(fx)["targets"]["t"]["records_written"] == 5  # the name now means the new file
    with fx.eng.connect() as c:
        org = c.execute(text("select org_id from users where email='admin@acme.com'")).scalar()
        env_id = c.execute(text("select id from environments where code='DEV' and org_id=:o"), {"o": org}).scalar()
    catalog.configure(fx.eng)
    conn = ManagedFilesConnector(ConnectionConfig(connector_type="managed_files", settings={"_org_id": org, "_env_id": env_id}))
    assert sum(len(b.records) for b in conn.read("#" + first["id"], batch_size=10)) == 3  # an exact id still reads the old one
    batches = conn.read("employees.csv", batch_size=2)  # a resumed read is pinned to the file it started on
    b1 = next(batches)
    batches.close()
    assert b1.next_cursor.endswith(":2")
    up(fx, "employees.csv", "id,name,salary\n99,New,1\n")  # a newer upload arrives meanwhile
    resumed = [r for b in conn.read("employees.csv", batch_size=2, cursor=b1.next_cursor) for r in b.records]
    assert [r["id"] for r in resumed] == ["3", "4", "5"]  # the rest of the SAME 5-row file, not the 1-row upload that arrived


def test_other_formats_flow_the_same_way(fx):
    x = Workbook()
    ws = x.active
    ws.title = "Staff"
    ws.append(["id", "name", "salary"])
    ws.append([1, "Ann", 10.5])
    ws.append([2, "Bob", None])
    buf = io.BytesIO()
    x.save(buf)
    up(fx, "staff.xlsx", buf.getvalue())
    up(fx, "staff.json", json.dumps({"data": [{"id": 3, "name": "Cy", "salary": 7}]}))
    up(fx, "staff.xml", "<staff><p><id>4</id><name>Dee</name><salary>8</salary></p><p><id>5</id><name>Eve</name><salary>9</salary></p></staff>")
    make_flow(fx, "staff.xlsx")
    assert run(fx)["targets"]["t"]["records_written"] == 2 and [r["who"] for r in out_rows(fx)] == ["ANN", "BOB"]
    for obj, expect in (("staff.json", ["CY"]), ("staff.xml", ["DEE", "EVE"])):
        code_ = obj.replace(".", "_")
        publish_flow(fx, code_, obj)
        assert run(fx, code_)["status"] == "SUCCEEDED" and [r["who"] for r in out_rows(fx)] == expect


def test_files_that_cannot_be_used_fail_the_run_with_an_explanation(fx):
    up(fx, "dup.csv", "id,name,name\n1,a,b\n")
    make_flow(fx, "dup.csv")
    r = run(fx)
    assert r["status"] == "FAILED" and "needs attention" in r["targets"]["t"]["error"] and "duplicate column names" in r["targets"]["t"]["error"]
    publish_flow(fx, "missing", "nope.csv")
    r2 = run(fx, "missing")
    assert r2["status"] == "FAILED" and "no usable uploaded file named 'nope.csv'" in r2["targets"]["t"]["error"]


def test_uploaded_files_are_scoped_to_their_environment_and_unavailable_to_agents(fx):
    up(fx, "employees.csv", CSV, env="TEST")  # same name, other environment
    make_flow(fx)  # the DEV flow must not see the TEST upload
    r = run(fx)
    assert r["status"] == "FAILED" and "no usable uploaded file" in r["targets"]["t"]["error"]
    from udi.platform import agent_exec
    with Session(fx.eng) as db:
        org = db.scalar(select(m.User.org_id).where(m.User.email == "admin@acme.com"))
        env = db.scalar(select(m.Environment).where(m.Environment.org_id == org, m.Environment.code == "DEV"))
        flow = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "uploads", "object": "employees.csv"}}], "edges": []}
        with pytest.raises(agent_exec.AgentExecError) as e:
            agent_exec.plan(db, org, env, flow, "some-agent")
    assert e.value.code == "AGENT_EXEC_MANAGED_FILES"

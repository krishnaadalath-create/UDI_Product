"""Oracle Fusion pack against the local simulator (the authors' MODEL of Fusion - see tests/fusion_sim.py)."""
import csv
import io
import json
import zipfile

import pytest

from fusion_sim import FusionSim, V
from udi.artifacts import LocalArtifactStore, set_store_for_tests
from udi.connectors.csv_connector import CsvConnector
from udi.connectors.fusion import FusionConnector
from udi.connectors.fusion import templates as tpl
from udi.connectors.fusion.catalog import Catalog
from udi.connectors.fusion.connector import parse_object
from udi.engine.executor import Executor
from udi.engine.graph import Flow
from udi.engine.store import Store
from udi.sdk import ConnectionConfig, ConnectorError, ConnectorRegistry
from udi.sdk.egress import EgressPolicy, set_policy_for_tests

ORG = "org1"
AP = {"kind": "fbdi", "code": "AP_INVOICES", "files": [{"name": "ApInvoicesInterface.csv", "columns": [
    {"name": "INVOICE_ID", "type": "integer", "required": True}, {"name": "INVOICE_NUM", "type": "string", "required": True, "max_length": 10},
    {"name": "INVOICE_DATE", "type": "date"}, {"name": "AMOUNT", "type": "number"}, {"name": "STATUS", "type": "string", "allowed": ["NEW", "HOLD"]}]}],
    "import": {"account": "fin$/payables$/import$", "job_name": "/oracle/apps/ess/financials/payables/invoices/transactions,APXIIMPT",
               "parameter_list": "#NULL,Y", "job_options": "InterfaceDetails=1,ImportOption=Y"}}
HDL = {"kind": "hdl", "code": "WORKER_LOAD", "files": [{"name": "Worker.dat", "object": "Worker", "columns": [
    {"name": "SourceSystemOwner", "type": "string", "required": True}, {"name": "PersonNumber", "type": "string", "required": True}]}],
    "import": {"account": "hcm/dataloader/import"}}
FAST = {"poll_interval_seconds": 0, "timeout_seconds": 5}


@pytest.fixture(autouse=True)
def env(tmp_path):
    set_policy_for_tests(EgressPolicy(allow_loopback=True, require_https=False))
    store = LocalArtifactStore(tmp_path / "artifacts")
    set_store_for_tests(store)
    yield store
    set_store_for_tests(None)
    set_policy_for_tests(None)


@pytest.fixture
def sim():
    s = FusionSim()
    yield s
    s.close()


def fsettings(sim, **over):
    return {"base_url": sim.base, "auth_type": "basic", "username": "svc", "password": "pw", "max_retries": "0", "_org_id": ORG, **over}


def fconn(sim, **over):
    return FusionConnector(ConnectionConfig(connector_type="fusion", settings=fsettings(sim, **over)))


def make_flow(tmp_path, sim, *, rows=None, obj="fbdi:AP_INVOICES@1", options=None, chunk=2, fusion=None, mapping=None):
    rows = rows if rows is not None else [{"id": str(i), "num": f"INV-{i}", "dt": "2026-12-31", "amt": f"{i}.50", "st": "NEW"} for i in range(1, 6)]
    with open(tmp_path / "in.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["id", "num", "dt", "amt", "st"])
        w.writeheader()
        w.writerows(rows)
    reg = ConnectorRegistry()
    reg.register_type("csv", CsvConnector)
    reg.register_type("fusion", FusionConnector)
    reg.register_connection("files", ConnectionConfig(connector_type="csv", settings={"base_dir": str(tmp_path)}))
    reg.register_connection("fusion", ConnectionConfig(connector_type="fusion", settings=fsettings(sim, **(fusion or {}))))
    mapping = mapping or [{"target": "INVOICE_ID", "source": "id"}, {"target": "INVOICE_NUM", "source": "num"}, {"target": "INVOICE_DATE", "source": "dt"},
                          {"target": "AMOUNT", "source": "amt"}, {"target": "STATUS", "source": "st"}]
    flow = Flow(code="ap", chunk_size=chunk, nodes=[
        {"id": "s", "type": "source", "config": {"connection": "files", "object": "in.csv"}},
        {"id": "m", "type": "map", "config": {"mappings": mapping}},
        {"id": "t", "type": "target", "config": {"connection": "fusion", "object": obj, "options": {**FAST, **(options or {})}}}],
        edges=[{"source": "s", "target": "m"}, {"source": "m", "target": "t"}])
    return Executor(reg, Store()), flow


def artifact_names(store, rid):
    return sorted(a.path.split(f"runs/{rid}/t/")[1] for a in store.list(f"runs/{rid}/t"))


def result_of(store, rid):
    return json.loads(store.get(f"runs/{rid}/t/fusion-result.json"))


def zip_csv(sub, name="ApInvoicesInterface.csv"):
    return list(csv.reader(io.StringIO(zipfile.ZipFile(io.BytesIO(sub["zip"])).read(name).decode())))


# ================================================================== FBDI end to end
def test_fbdi_end_to_end_generate_validate_upload_submit_poll_capture(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    ex, flow = make_flow(tmp_path, sim)
    rid = ex.prepare(flow)
    res = ex.execute(rid)
    assert res.status == "SUCCEEDED" and res.targets["t"]["records_written"] == 5
    assert len(sim.submissions) == 1  # submitted exactly once
    sub = sim.submissions[0]
    assert sub["op"] == "importBulkData" and sub["account"] == "fin$/payables$/import$" and sub["job_name"].endswith("APXIIMPT")
    assert sub["parameter_list"] == "#NULL,Y" and sub["job_options"] == "InterfaceDetails=1,ImportOption=Y"
    assert sub["file_name"].startswith("AP_INVOICES_") and sub["file_name"].endswith("_t.zip") and rid[:8] in sub["file_name"]
    assert sub["files"] == ["ApInvoicesInterface.csv"]
    rows = zip_csv(sub)
    assert rows[0] == ["1", "INV-1", "2026/12/31", "1.50", "NEW"] and len(rows) == 5 and rows[4][1] == "INV-5"  # no header; order kept across 3 chunks
    assert sim.polls == 3  # WAIT -> RUNNING -> SUCCEEDED
    r = result_of(env, rid)
    assert (r["outcome"], r["status"], r["job_id"], r["rows"], r["error_count"]) == ("succeeded", "SUCCEEDED", sub["job_id"], 5, 0)
    assert r["sha256"] and r["catalog"] == {"version": "1", "overrides": "none"} and r["files"] == {"ApInvoicesInterface.csv": 5}
    names = artifact_names(env, rid)
    assert any(n.endswith(".zip") for n in names) and any(n.startswith("ess-") for n in names)
    assert "fusion-state.json" in names and "fusion-result.json" in names
    assert env.get(f"runs/{rid}/t/{sub['file_name']}") == sub["zip"]  # the stored artifact is byte-identical to what was uploaded


def test_job_error_fails_the_target_with_counts_in_the_message_and_details_in_artifacts(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    sim.plan = lambda sub: (["RUNNING", "ERROR"], "start\nERROR: row 3 rejected, supplier ACME-SECRET missing\nORA-01400: cannot insert NULL\nend\n")
    ex, flow = make_flow(tmp_path, sim)
    rid = ex.prepare(flow)
    res = ex.execute(rid)
    assert res.status == "FAILED"
    err = res.targets["t"]["error"]
    assert f"Fusion job {sim.submissions[0]['job_id']} ended with status ERROR and 2 error line(s)" in err and "ACME-SECRET" not in err  # counts only
    r = result_of(env, rid)
    assert r["outcome"] == "failed" and r["error_count"] == 2 and any("ACME-SECRET" in e for e in r["errors"])  # detail lives in the artifact
    again = ex.resume(rid)
    assert again.targets["t"]["status"] == "FAILED" and len(sim.submissions) == 1  # re-reports the recorded outcome, never resubmits


@pytest.mark.parametrize("status,log,policy,outcome", [
    ("WARNING", "ok\n", "fail", "failed"), ("WARNING", "ok\n", "succeed", "warning"),
    ("SUCCEEDED", "ERROR: 2 rows rejected\n", "fail", "failed"), ("SUCCEEDED", "ERROR: 2 rows rejected\n", "succeed", "warning"),
    ("SUCCEEDED", "all fine\n", "fail", "succeeded"), ("CANCELLED", "", "succeed", "failed"), ("ERROR_MANUAL_RECOVERY", "", "succeed", "failed")])
def test_outcome_policy_matrix(tmp_path, sim, env, status, log, policy, outcome):
    tpl.create_version(ORG, AP)
    sim.plan = lambda sub: ([status], log)
    ex, flow = make_flow(tmp_path, sim, options={"warning_policy": policy})
    rid = ex.prepare(flow)
    res = ex.execute(rid)
    assert result_of(env, rid)["outcome"] == outcome and res.status == ("FAILED" if outcome == "failed" else "SUCCEEDED")


def test_resume_after_a_poll_timeout_continues_polling_and_never_resubmits(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    sim.plan = lambda sub: (["RUNNING"] * 10_000, "")
    ex, flow = make_flow(tmp_path, sim, options={"timeout_seconds": 0.15, "poll_interval_seconds": 0.02})
    rid = ex.prepare(flow)
    r1 = ex.execute(rid)
    assert r1.status == "FAILED" and "still RUNNING" in r1.targets["t"]["error"]
    assert "will NOT be submitted again" in r1.targets["t"]["error"] and len(sim.submissions) == 1
    state = json.loads(env.get(f"runs/{rid}/t/fusion-state.json"))
    assert state["phase"] == "submitted" and state["job_id"] == sim.submissions[0]["job_id"]
    sim.jobs[state["job_id"]]["statuses"] = ["SUCCEEDED"]  # the job finishes in Fusion meanwhile
    r2 = ex.resume(rid)
    assert r2.status == "SUCCEEDED" and len(sim.submissions) == 1  # exactly one job for the whole run
    assert result_of(env, rid)["outcome"] == "succeeded" and r2.targets["t"]["records_written"] == 5


def test_transient_poll_failures_are_tolerated_but_not_forever(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    n = {"c": 0}
    real = sim._erp_get

    def flaky(r):
        if "ESSJobStatusRF" in r.query.get("finder", ""):
            n["c"] += 1
            if n["c"] <= 2:
                return 503, {}, {"title": "busy"}
        return real(r)
    sim._erp_get = flaky
    ex, flow = make_flow(tmp_path, sim)
    assert ex.execute(ex.prepare(flow)).status == "SUCCEEDED"
    sim._erp_get = lambda r: (503, {}, {}) if "ESSJobStatusRF" in r.query.get("finder", "") else real(r)
    ex2, flow2 = make_flow(tmp_path, sim)
    res = ex2.execute(ex2.prepare(flow2))
    assert res.status == "FAILED" and "503" in res.targets["t"]["error"]


# ================================================================== the ambiguous-submission problem
def test_ambiguous_submit_refuses_to_guess_and_never_creates_a_second_job_by_itself(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    sim.fail_submit = [("accept_then_fail", 502)]  # Fusion accepts the job but the caller only sees a 502
    ex, flow = make_flow(tmp_path, sim)
    rid = ex.prepare(flow)
    r1 = ex.execute(rid)
    assert r1.status == "FAILED" and "UNCERTAIN SUBMISSION" in r1.targets["t"]["error"] and "Scheduled Processes" in r1.targets["t"]["error"]
    assert len(sim.submissions) == 1 and json.loads(env.get(f"runs/{rid}/t/fusion-state.json"))["phase"] == "intent"
    r2 = ex.resume(rid)  # retrying must not blindly resubmit
    assert r2.status == "FAILED" and "UNCERTAIN SUBMISSION" in r2.targets["t"]["error"] and len(sim.submissions) == 1


def test_submit_response_without_a_job_id_is_treated_as_uncertain(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    sim.fail_submit = [("accept_no_id", 200)]
    ex, flow = make_flow(tmp_path, sim)
    res = ex.execute(ex.prepare(flow))
    assert res.status == "FAILED" and "did not contain a job id" in res.targets["t"]["error"] and len(sim.submissions) == 1


def test_definitive_rejection_withdraws_the_intent_so_a_retry_is_safe(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    sim.fail_submit = [("reject", 400)]
    ex, flow = make_flow(tmp_path, sim)
    rid = ex.prepare(flow)
    r1 = ex.execute(rid)
    assert r1.status == "FAILED" and "HTTP 400" in r1.targets["t"]["error"]
    assert "SECRET-DETAIL-VALUE" not in r1.targets["t"]["error"] and sim.submissions == []  # server detail not echoed by default
    assert json.loads(env.get(f"runs/{rid}/t/fusion-state.json")).get("phase") is None
    r2 = ex.resume(rid)
    assert r2.status == "SUCCEEDED" and len(sim.submissions) == 1


def test_on_uncertain_resubmit_is_an_explicit_operator_choice(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    sim.fail_submit = [("accept_then_fail", 502)]
    ex, flow = make_flow(tmp_path, sim, options={"on_uncertain": "resubmit"})
    rid = ex.prepare(flow)
    assert ex.execute(rid).status == "FAILED"
    assert ex.resume(rid).status == "SUCCEEDED" and len(sim.submissions) == 2  # operator accepted the duplicate-job risk


def test_a_crash_between_intent_and_call_is_also_uncertain(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    ex, flow = make_flow(tmp_path, sim)
    rid = ex.prepare(flow)
    import udi.connectors.fusion.load as L
    real = L.FusionClient.call

    def boom(self, code, v, **k):
        if code == "erp.import_bulk":
            raise KeyboardInterrupt("worker killed")
        return real(self, code, v, **k)
    L.FusionClient.call = boom
    try:
        with pytest.raises(KeyboardInterrupt):
            ex.execute(rid)
    finally:
        L.FusionClient.call = real
    assert sim.submissions == [] and json.loads(env.get(f"runs/{rid}/t/fusion-state.json"))["phase"] == "intent"
    assert "UNCERTAIN SUBMISSION" in ex.resume(rid).targets["t"]["error"] and sim.submissions == []


# ================================================================== durability / spool / validation
def test_chunks_spooled_by_one_worker_are_finalised_by_another(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    o = {**FAST, "run_id": "RUN1", "target_id": "t"}
    obj = "fbdi:AP_INVOICES@1"

    def recs(lo, hi):
        return [{"INVOICE_ID": i, "INVOICE_NUM": f"N{i}", "STATUS": "NEW"} for i in range(lo, hi)]
    a = fconn(sim)
    a.prepare_write(obj)
    assert a.reconcile(obj, "RUN1:t:0") is False
    assert a.write(obj, recs(1, 3), idempotency_key="RUN1:t:0", options=o).written == 2
    assert a.reconcile(obj, "RUN1:t:0") is True
    dup = a.write(obj, recs(1, 3), idempotency_key="RUN1:t:0", options=o)
    assert dup.skipped_duplicate and dup.written == 0  # replaying a spooled chunk changes nothing
    a.close()
    b = fconn(sim)  # "another worker": fresh process state, same shared store
    b.write(obj, recs(3, 5), idempotency_key="RUN1:t:1", options=o)
    b.finalize_write(obj, options=o)
    assert [r[0] for r in zip_csv(sim.submissions[0])] == ["1", "2", "3", "4"]
    b.finalize_write(obj, options=o)  # idempotent
    assert len(sim.submissions) == 1


def test_validation_failure_stops_before_anything_is_uploaded_and_names_row_and_column(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    rows = [{"id": "1", "num": "OK", "dt": "2026-12-31", "amt": "1", "st": "NEW"},
            {"id": "x", "num": "WAY-TOO-LONG-INVOICE", "dt": "31/12/2026", "amt": "1", "st": "WEIRD"}]
    ex, flow = make_flow(tmp_path, sim, rows=rows, chunk=10)
    res = ex.execute(ex.prepare(flow))
    err = res.targets["t"]["error"]
    assert res.status == "FAILED" and "do not satisfy the FBDI template" in err
    assert "row 2 INVOICE_ID" in err and "WEIRD" not in err and "WAY-TOO-LONG" not in err
    assert sim.submissions == [] and sim.docs == {}


def test_template_version_must_be_explicit_and_must_exist(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    for bad in ("fbdi:AP_INVOICES", "fbdi:AP_INVOICES@x", "fbdi:AP_INVOICES@"):
        with pytest.raises(ConnectorError, match="explicit template version"):
            parse_object(bad)
    with pytest.raises(ConnectorError) as e:
        fconn(sim).prepare_write("fbdi:AP_INVOICES@9")
    assert e.value.code == "TEMPLATE_NOT_FOUND"
    with pytest.raises(ConnectorError) as e2:
        fconn(sim).prepare_write("fbdi:NOPE@1")
    assert e2.value.code == "TEMPLATE_NOT_FOUND"
    with pytest.raises(ConnectorError, match="must start with"):
        parse_object("workers")
    assert parse_object("fbdi:AP_INVOICES@3") == ("fbdi", "AP_INVOICES", 3) and parse_object("rest:/a/b") == ("rest", "/a/b", None)


def test_empty_result_is_skipped_by_default_and_can_be_made_an_error(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    ex, flow = make_flow(tmp_path, sim, rows=[])
    rid = ex.prepare(flow)
    res = ex.execute(rid)
    assert res.status == "SUCCEEDED" and sim.submissions == [] and sim.docs == {} and result_of(env, rid)["outcome"] == "skipped"
    ex2, flow2 = make_flow(tmp_path, sim, rows=[], options={"empty": "fail"})
    r2 = ex2.execute(ex2.prepare(flow2))
    assert r2.status == "FAILED" and "no records" in r2.targets["t"]["error"]


def test_template_versions_are_pinned_per_flow(tmp_path, sim, env):
    v1 = tpl.create_version(ORG, AP)
    altered = json.loads(json.dumps(AP))
    altered["files"][0]["columns"].append({"name": "EXTRA", "type": "string"})
    v2 = tpl.create_version(ORG, altered)
    assert (v1["version"], v2["version"]) == (1, 2)
    ex, flow = make_flow(tmp_path, sim, obj="fbdi:AP_INVOICES@1")
    ex.execute(ex.prepare(flow))
    ex2, flow2 = make_flow(tmp_path, sim, obj="fbdi:AP_INVOICES@2")
    ex2.execute(ex2.prepare(flow2))
    assert [len(zip_csv(s)[0]) for s in sim.submissions] == [5, 6]  # each flow produced exactly the version it names


# ================================================================== HDL and ESS
def test_hdl_upload_then_load_poll_and_messages(tmp_path, sim, env):
    tpl.create_version(ORG, HDL)
    sim.hdl_plan = (["IN_PROGRESS", "COMPLETED"],)
    rows = [{"id": str(i), "num": f"P{i}", "dt": "", "amt": "", "st": ""} for i in range(1, 4)]
    ov = {"hdl.status": {"statuses": {"ok": ["COMPLETED"], "warning": [], "error": ["ERROR"]}}}
    ex, flow = make_flow(tmp_path, sim, rows=rows, obj="hdl:WORKER_LOAD@1", fusion={"catalog_overrides": json.dumps(ov)},
                         mapping=[{"target": "SourceSystemOwner", "const": "UDI"}, {"target": "PersonNumber", "source": "num"}])
    rid = ex.prepare(flow)
    res = ex.execute(rid)
    assert res.status == "SUCCEEDED"
    up = next(iter(sim.docs.values()))
    assert up["account"] == "hcm/dataloader/import" and up["file_name"].startswith("WORKER_LOAD_")
    sub = sim.submissions[0]
    assert sub["op"] == "hdl" and sub["body"] == {"contentId": sub["content_id"], "fileAction": "IMPORT_AND_LOAD"}
    lines = zipfile.ZipFile(io.BytesIO(sub["zip"])).read("Worker.dat").decode().splitlines()
    assert lines == ["METADATA|Worker|SourceSystemOwner|PersonNumber", "MERGE|Worker|UDI|P1", "MERGE|Worker|UDI|P2", "MERGE|Worker|UDI|P3"]
    r = result_of(env, rid)
    assert r["kind"] == "hdl" and r["content_id"] == sub["content_id"] and r["job_id"] == sub["job_id"]


def test_hdl_load_errors_come_from_the_messages_resource(tmp_path, sim, env):
    tpl.create_version(ORG, HDL)
    sim.hdl_plan = (["ERROR"],)
    sim.hdl_messages = ["Person P2 failed validation", "Person P3 duplicate"]
    rows = [{"id": "1", "num": "P1", "dt": "", "amt": "", "st": ""}]
    ex, flow = make_flow(tmp_path, sim, rows=rows, obj="hdl:WORKER_LOAD@1", fusion={"catalog_overrides": json.dumps({"hdl.status": {"statuses": {"error": ["ERROR"]}}})},
                         mapping=[{"target": "SourceSystemOwner", "const": "UDI"}, {"target": "PersonNumber", "source": "num"}])
    rid = ex.prepare(flow)
    res = ex.execute(rid)
    assert res.status == "FAILED" and "2 error line(s)" in res.targets["t"]["error"] and "P2" not in res.targets["t"]["error"]
    assert result_of(env, rid)["errors"] == ["Person P2 failed validation", "Person P3 duplicate"]


def test_ess_target_submits_and_polls_a_job_without_data(tmp_path, sim, env):
    ex, flow = make_flow(tmp_path, sim, rows=[], obj="ess:submit",
                         options={"job_package": "/oracle/apps/ess/financials/payables", "job_def": "PostInvoices", "parameters": "1,2,#NULL"})
    rid = ex.prepare(flow)
    assert ex.execute(rid).status == "SUCCEEDED"
    sub = sim.submissions[0]
    assert sub["op"] == "submitESSJobRequest" and sub["body"]["JobDefName"] == "PostInvoices" and sub["body"]["ESSParameters"] == "1,2,#NULL"
    bad, flow2 = make_flow(tmp_path, sim, rows=[], obj="ess:submit")
    assert "job_package" in bad.execute(bad.prepare(flow2)).targets["t"]["error"]


# ================================================================== REST + BI Publisher
def test_rest_source_pagination_has_more_query_and_schema(tmp_path, sim, env):
    c = fconn(sim)
    rows = [r for b in c.read("rest:/hcmRestApi/resources/{api_version}/workers", batch_size=100, options={"page_size": 3}) for r in b.records]
    assert [r["PersonNumber"] for r in rows] == [f"P{i:03d}" for i in range(1, 8)] and rows[0]["Dept_Name"] == "D1"
    gets = [q for q in sim.requests if q.path.endswith("/workers")]
    assert [(q.query["offset"], q.query["limit"], q.query["onlyData"]) for q in gets] == [("0", "3", "true"), ("3", "3", "true"), ("6", "3", "true")]
    filt = [r for b in c.read(f"rest:/hcmRestApi/resources/{V}/workers", batch_size=100, options={"q": "Dept.Name=D0"}) for r in b.records]
    assert [r["PersonNumber"] for r in filt] == ["P002", "P004", "P006"]
    sch = c.discover_schema(f"rest:/hcmRestApi/resources/{V}/workers")
    assert {"PersonId", "PersonNumber", "Dept_Name"} <= {f.name for f in sch.fields}


def test_rest_write_creates_records_and_upsert_sets_the_header(tmp_path, sim, env):
    c = fconn(sim)
    res = c.write(f"rest:/hcmRestApi/resources/{V}/workers", [{"PersonNumber": "N1"}, {"PersonNumber": "N2"}], idempotency_key="r:t:0",
                  options={"upsert": True, "id_path": "PersonId"})
    assert res.written == 2 and res.external_ids == ["1001", "1002"] and [h.get("upsert-mode") for h in sim.create_headers] == ["true", "true"]
    c.write(f"rest:/hcmRestApi/resources/{V}/workers", [{"PersonNumber": "N3"}], idempotency_key="r:t:1", options={})
    assert "upsert-mode" not in sim.create_headers[-1]


def test_bip_report_csv_and_xml_with_parameters_and_faults(tmp_path, sim, env):
    sim.reports["/Custom/HR/Employees.xdo"] = ("csv", "ID,NAME\n1,Ann\n2,Bob\n")
    sim.reports["/Custom/HR/Xml.xdo"] = ("xml", "<DATA_DS><G_1><ID>1</ID><NAME>Ann</NAME></G_1><G_1><ID>2</ID><NAME>Bob</NAME></G_1></DATA_DS>")
    c = fconn(sim)
    got = [r for b in c.read("bip:/Custom/HR/Employees.xdo", batch_size=10, options={"parameters": {"dept": ["A", "B"], "year": 2026}}) for r in b.records]
    assert got == [{"ID": "1", "NAME": "Ann"}, {"ID": "2", "NAME": "Bob"}]
    body = sim.last_report_request
    assert "/Custom/HR/Employees.xdo" in body and ">csv<" in body and ">dept<" in body and ">A<" in body and ">B<" in body and ">2026<" in body
    xml = [r for b in c.read("bip:/Custom/HR/Xml.xdo", batch_size=10, options={"format": "xml", "row_path": "G_1"}) for r in b.records]
    assert [r["NAME"] for r in xml] == ["Ann", "Bob"]
    auto = [r for b in c.read("bip:/Custom/HR/Xml.xdo", batch_size=10, options={"format": "xml"}) for r in b.records]
    assert [r["ID"] for r in auto] == ["1", "2"]
    with pytest.raises(ConnectorError) as e:
        list(c.read("bip:/Custom/Nope.xdo", batch_size=1))
    assert e.value.code == "SOAP_FAULT"
    with pytest.raises(ConnectorError, match="csv or xml"):
        list(c.read("bip:/Custom/HR/Employees.xdo", batch_size=1, options={"format": "pdf"}))
    assert c.discover_schema("bip:/Custom/HR/Employees.xdo").fields[0].name == "ID"
    for kind in ("fbdi", "hdl", "ess"):
        with pytest.raises(ConnectorError, match="can only be written"):
            list(c.read(f"{kind}:X@1", batch_size=1))


# ================================================================== catalogue: versioning, overrides, provenance
def test_catalogue_overrides_change_requests_without_code_changes_and_are_recorded(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    ov = {"erp.import_bulk": {"body": {"NotificationCode": "99", "CustomField": "{file_name}", "CallbackURL": None}}}
    ex, flow = make_flow(tmp_path, sim, fusion={"catalog_overrides": json.dumps(ov)})
    rid = ex.prepare(flow)
    assert ex.execute(rid).status == "SUCCEEDED"
    body = sim.submissions[0]["body"]
    assert body["NotificationCode"] == "99" and body["CustomField"] == sim.submissions[0]["file_name"] and "CallbackURL" not in body
    r = result_of(env, rid)
    assert r["catalog"]["version"] == "1" and r["catalog"]["overrides"] == Catalog(overrides=ov).digest and r["catalog"]["overrides"] != "none"


def test_status_vocabulary_is_data_not_code(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    sim.plan = lambda sub: (["DONE_OK"], "")
    ex, flow = make_flow(tmp_path, sim, fusion={"catalog_overrides": json.dumps({"ess.status": {"statuses": {"ok": ["DONE_OK"]}}})})
    assert ex.execute(ex.prepare(flow)).status == "SUCCEEDED"


def test_invalid_catalogue_configuration_is_rejected_early(sim):
    for ov, msg in (({"nope.action": {}}, "unknown action"), ({"ess.status": {"path": "http://evil/x"}}, "absolute-path-only"),
                    ({"ess.status": {"path": "//evil/x"}}, "absolute-path-only"), ({"ess.status": {"path": "/a/../b"}}, "absolute-path-only"),
                    ({"ess.status": {"method": "DELETE"}}, "method"), ({"ess.status": {"bogus": 1}}, "unsupported key"),
                    ({"ess.status": 5}, "must be an object")):
        with pytest.raises(ConnectorError, match=msg):
            fconn(sim, catalog_overrides=json.dumps(ov)).client
    with pytest.raises(ConnectorError, match="catalog configuration"):
        fconn(sim, catalog_version="99").client
    with pytest.raises(ConnectorError, match="catalog configuration"):
        fconn(sim, catalog_overrides="not json").client
    meta = fconn(sim).get_metadata()
    assert meta["catalog_version"] == "1" and meta["actions"]["erp.import_bulk"]["verified"] is False and meta["connector_type"] == "fusion"


def test_unknown_placeholder_in_an_override_is_a_clear_error(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    ex, flow = make_flow(tmp_path, sim, fusion={"catalog_overrides": json.dumps({"erp.import_bulk": {"body": {"X": "{no_such_variable}"}}})})
    res = ex.execute(ex.prepare(flow))
    assert res.status == "FAILED" and "no_such_variable" in res.targets["t"]["error"] and sim.submissions == []


# ================================================================== auth / security
def test_connection_test_auth_and_secrets_never_appear_in_errors(sim):
    fconn(sim).test_connection()
    with pytest.raises(ConnectorError) as e:
        fconn(sim, password="WRONG-PASSWORD-xyz").test_connection()
    assert e.value.code == "AUTH_FAILED" and "WRONG-PASSWORD-xyz" not in str(e.value)
    c = fconn(sim, test_path="/hcmRestApi/resources/{api_version}/nothing")
    with pytest.raises(ConnectorError) as e2:
        c.test_connection()
    assert e2.value.code == "NOT_FOUND"


def test_validate_config_requires_a_pod_url_and_authentication():
    def v(**s):
        return FusionConnector(ConnectionConfig(connector_type="fusion", settings={})).validate_config(ConnectionConfig(connector_type="fusion", settings=s))
    assert any("absolute URL" in p for p in v(base_url="nope", auth_type="basic", username="u", password="p"))
    assert any("without credentials" in p for p in v(base_url="https://u:p@h", auth_type="basic", username="u", password="p"))
    assert any("requires authentication" in p for p in v(base_url="https://h.example.com"))
    assert any("password is required" in p for p in v(base_url="https://h.example.com", auth_type="basic", username="u"))
    assert v(base_url="https://h.example.com", auth_type="basic", username="u", password="p") == []
    assert v(base_url="https://h.example.com", auth_type="oauth2_client_credentials", token_url="https://idp/t", client_id="c", client_secret="s") == []


def test_oauth_client_credentials_authenticates_to_fusion():
    s = FusionSim(token="oauth-tok")
    try:
        c = FusionConnector(ConnectionConfig(connector_type="fusion", settings={
            "base_url": s.base, "auth_type": "oauth2_client_credentials", "token_url": s.base + "/oauth/token", "client_id": "c", "client_secret": "s", "max_retries": "0"}))
        c.test_connection()
        assert any(q.headers.get("authorization") == "Bearer oauth-tok" for q in s.requests)
    finally:
        s.close()


def test_production_egress_policy_blocks_a_pod_url_pointing_inside(sim):
    set_policy_for_tests(EgressPolicy())
    with pytest.raises(ConnectorError) as e:
        fconn(sim).test_connection()
    assert e.value.code == "EGRESS_DENIED" and sim.requests == []
    for base in ("https://169.254.169.254", "https://localhost"):
        with pytest.raises(ConnectorError):
            FusionConnector(ConnectionConfig(connector_type="fusion", settings=fsettings(sim, base_url=base))).test_connection()


def test_error_detail_is_opt_in_because_it_may_contain_business_data(tmp_path, sim, env):
    tpl.create_version(ORG, AP)
    sim.fail_submit = [("reject", 400)]
    ex, flow = make_flow(tmp_path, sim, fusion={"error_detail": "true"})
    res = ex.execute(ex.prepare(flow))
    assert "SECRET-DETAIL-VALUE" in res.targets["t"]["error"]  # only because the administrator asked for it


def test_capabilities_and_target_columns_come_from_the_template(tmp_path, sim, env):
    caps = FusionConnector.capabilities()
    assert caps.connector_type == "fusion" and caps.async_jobs and caps.can_read and caps.can_write and "oauth2_client_credentials" in caps.auth_methods
    tpl.create_version(ORG, AP)
    c = fconn(sim)
    assert c.target_columns("fbdi:AP_INVOICES@1") == ["INVOICE_ID", "INVOICE_NUM", "INVOICE_DATE", "AMOUNT", "STATUS"]
    assert c.target_columns("ess:submit") is None
    sch = c.discover_schema("fbdi:AP_INVOICES@1")
    assert [f.name for f in sch.fields][:2] == ["INVOICE_ID", "INVOICE_NUM"] and sch.fields[0].type == "integer" and sch.fields[0].nullable is False


def test_template_storage_is_versioned_immutable_and_org_scoped(env):
    assert tpl.list_templates(ORG) == []
    assert tpl.create_version(ORG, AP) == {"kind": "fbdi", "code": "AP_INVOICES", "version": 1}
    assert tpl.create_version(ORG, AP)["version"] == 2 and tpl.create_version("other", AP)["version"] == 1
    assert tpl.list_versions(ORG, "fbdi", "AP_INVOICES") == [1, 2]
    assert tpl.list_templates(ORG) == [{"kind": "fbdi", "code": "AP_INVOICES", "versions": [1, 2]}]
    assert tpl.get_template(ORG, "fbdi", "AP_INVOICES", 1)["version"] == 1
    with pytest.raises(Exception, match="does not exist"):
        tpl.get_template("other", "fbdi", "AP_INVOICES", 2)  # another organisation's versions are invisible
    with pytest.raises(Exception):
        tpl.create_version(ORG, {"kind": "fbdi", "code": "bad", "files": []})

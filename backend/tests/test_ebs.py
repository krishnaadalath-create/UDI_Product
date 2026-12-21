"""Oracle EBS connector against the local simulator (the authors' MODEL of EBS ISG - see tests/ebs_sim.py)."""
import csv
import json

import pytest

from ebs_sim import EbsSim
from udi.artifacts import LocalArtifactStore, set_store_for_tests
from udi.connectors.csv_connector import CsvConnector
from udi.connectors.ebs import EbsConnector
from udi.connectors.ebs.catalog import Catalog
from udi.connectors.ebs.connector import parse_object, records_of
from udi.engine.executor import Executor
from udi.engine.graph import Flow
from udi.engine.store import Store
from udi.sdk import ConnectionConfig, ConnectorError, ConnectorRegistry
from udi.sdk.egress import EgressPolicy, set_policy_for_tests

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
    s = EbsSim()
    yield s
    s.close()


def settings(sim, **over):
    return {"base_url": sim.base, "auth_type": "basic", "username": "apps_svc", "password": "pw", "max_retries": "0", "request_service": "XX_REQ",
            "responsibility": "ORDER_MGMT_SUPER_USER", "resp_application": "ONT", "org_id": "204", **over}


def conn(sim, **over):
    return EbsConnector(ConnectionConfig(connector_type="ebs", settings=settings(sim, **over)))


def rows(c, obj="isg:XX_ORDERS/get_orders", **o):
    return [r for b in c.read(obj, batch_size=3, options=o) for r in b.records]


# ------------------------------------------------------------------ configuration
def test_object_names_and_catalogue_overrides_are_validated():
    assert parse_object("isg:XX_ORDERS/get_orders") == ("isg", "XX_ORDERS", "get_orders")
    assert parse_object("request:ONT.OEOIMP") == ("request", "ONT", "OEOIMP")
    for bad in ("isg:a", "isg:../x/y", "isg:a/b/c", "request:ONT", "table:x", "isg:a b/c", "request:ONT.OE;DROP"):
        with pytest.raises(ConnectorError):
            parse_object(bad)
    with pytest.raises(Exception):
        Catalog("1", {"nope": {}})
    with pytest.raises(Exception):
        Catalog("1", {"isg.call": {"path": "https://evil.example/x"}})
    with pytest.raises(Exception):
        Catalog("1", {"isg.call": {"path": "/a/../b"}})
    with pytest.raises(Exception):
        Catalog("1", {"isg.call": {"surprise": 1}})
    c = Catalog("1", {"isg.call": {"notes": "x"}})
    assert c.digest != "none" and all(a["verified"] is False for a in c.actions.values())  # nothing is claimed as verified


def test_config_problems_are_reported_without_secrets(sim):
    c = conn(sim)
    assert c.validate_config(ConnectionConfig(connector_type="ebs", settings=settings(sim))) == []
    probs = c.validate_config(ConnectionConfig(connector_type="ebs", settings={"base_url": "https://u:p@h/", "auth_type": "none", "request_service": "a b", "org_id": "x"}))
    assert len(probs) == 4 and not any("p@h" in p or "u:p" in p for p in probs)
    assert any("password" in p for p in conn(sim).validate_config(ConnectionConfig(connector_type="ebs", settings={"base_url": sim.base, "auth_type": "basic", "username": "u"})))
    assert EbsConnector.capabilities().secure_agent_compatible and EbsConnector.capabilities().idempotency


def test_connection_test_distinguishes_bad_credentials_from_a_working_listener(sim):
    conn(sim).test_connection()
    with pytest.raises(ConnectorError) as e:
        conn(sim, password="wrong").test_connection()
    assert e.value.code == "AUTH_FAILED" and "wrong" not in str(e.value)


# ------------------------------------------------------------------ read
def test_read_unwraps_the_collection_flattens_and_sends_the_rest_header(sim):
    got = rows(conn(sim))
    assert len(got) == 7 and got[0] == {"ORDER_ID": 1, "CUSTOMER": "Cust 1", "AMOUNT": 10.5, "SHIP.CITY": "City1"}  # '@xmlns' annotation dropped, nested -> dotted
    h = sim.headers_seen[0]
    assert h == {"SecurityGroup": "STANDARD", "NLSLanguage": "AMERICAN", "Responsibility": "ORDER_MGMT_SUPER_USER", "RespApplication": "ONT", "Org_Id": "204"}
    assert sim.requests[0].headers["authorization"].startswith("Basic ") and sim.requests[0].method == "POST"


def test_a_single_row_answer_is_one_record_and_unflattened_mode(sim):
    one = rows(conn(sim), "isg:XX_ORDERS/get_one", flatten=False)
    assert len(one) == 1 and one[0]["SHIP"] == {"CITY": "City1"}
    assert records_of(None, True) == [] and records_of({"X": {"Y": []}}, True) == []


def test_paged_read_uses_the_operations_own_parameters_and_resumes_from_a_cursor(sim):
    c = conn(sim)
    pg = {"offset_param": "P_OFFSET", "limit_param": "P_LIMIT"}
    got = rows(c, pagination=pg, page_size=3)
    assert [r["ORDER_ID"] for r in got] == list(range(1, 8)) and len(sim.requests) == 3  # 3 + 3 + 1: stops on a short page
    batches = list(c.read("isg:XX_ORDERS/get_orders", batch_size=3, cursor="3", options={"pagination": pg, "page_size": 3}))
    assert [r["ORDER_ID"] for b in batches for r in b.records] == [4, 5, 6, 7] and batches[0].next_cursor == "6"
    with pytest.raises(ConnectorError):
        rows(c, pagination={"offset_param": "P_OFFSET"})
    # without server-side paging a resumed read skips what was already delivered
    assert [r["ORDER_ID"] for b in c.read("isg:XX_ORDERS/get_orders", batch_size=2, cursor="5") for r in b.records] == [6, 7]


def test_business_failure_inside_a_200_is_an_error_without_leaking_row_data(sim):
    sim.fail_create[1] = "Order exists"
    c = conn(sim)
    with pytest.raises(ConnectorError) as e:
        c.write("isg:XX_ORDERS/create_order", [{"ORDER_ID": 1}], idempotency_key="r1:t:0")
    assert e.value.code == "EBS_API_ERROR" and "Order exists" in str(e.value) and "E" in str(e.value)


def test_schema_discovery_infers_types(sim):
    s = conn(sim).discover_schema("isg:XX_ORDERS/get_orders")
    assert {f.name: f.type for f in s.fields}["ORDER_ID"] in ("integer", "number") and "SHIP.CITY" in {f.name for f in s.fields}
    with pytest.raises(ConnectorError):
        conn(sim).discover_schema("request:ONT.OEOIMP")


# ------------------------------------------------------------------ write
def test_write_per_record_is_idempotent_by_chunk_key(sim):
    c = conn(sim)
    recs = [{"ORDER_ID": i} for i in (11, 12, 13)]
    assert c.write("isg:XX_ORDERS/create_order", recs, idempotency_key="r1:t:0", options={}).written == 3
    assert c.reconcile("isg:XX_ORDERS/create_order", "r1:t:0") is True and c.reconcile("isg:XX_ORDERS/create_order", "r1:t:1") is False
    again = c.write("isg:XX_ORDERS/create_order", recs, idempotency_key="r1:t:0", options={})
    assert again.written == 0 and again.skipped_duplicate and len(sim.created) == 3  # never applied twice


def test_partial_failure_resumes_after_the_records_already_applied(sim):
    c = conn(sim)
    recs = [{"ORDER_ID": i} for i in (21, 22, 23, 24)]
    sim.fail_create[23] = "bad customer"
    with pytest.raises(ConnectorError) as e:
        c.write("isg:XX_ORDERS/create_order", recs, idempotency_key="r2:t:0")
    assert "applied before this one in the chunk: 2" in str(e.value) and len(sim.created) == 2
    del sim.fail_create[23]
    assert c.write("isg:XX_ORDERS/create_order", recs, idempotency_key="r2:t:0").written == 2  # only 23 and 24
    assert [x["ORDER_ID"] for x in sim.created] == [21, 22, 23, 24]


def test_record_param_and_batch_param_shapes(sim):
    c = conn(sim)
    c.write("isg:XX_ORDERS/create_order", [{"ORDER_ID": 31}], idempotency_key="r3:t:0", options={"record_param": "P_ORDER", "input": {"P_FLAG": "Y"}})
    assert sim.created[-1] == {"P_FLAG": "Y", "P_ORDER": {"ORDER_ID": 31}}
    c.write("isg:XX_ORDERS/create_many", [{"ORDER_ID": 41}, {"ORDER_ID": 42}], idempotency_key="r3:t:1", options={"batch_param": "P_ORDERS"})
    assert [x["ORDER_ID"] for x in sim.created[-2:]] == [41, 42]


def test_an_ambiguous_failure_is_uncertain_and_never_blindly_repeated(sim):
    c = conn(sim)
    sim.create_http.append(("accept_then_fail", 502))  # EBS applied it but the caller only saw a gateway error
    with pytest.raises(ConnectorError) as e:
        c.write("isg:XX_ORDERS/create_order", [{"ORDER_ID": 51}], idempotency_key="r4:t:0")
    assert e.value.code == "UNCERTAIN_SUBMISSION" and not e.value.retryable and len(sim.created) == 1
    assert c.reconcile("isg:XX_ORDERS/create_order", "r4:t:0") is None  # cannot tell
    with pytest.raises(ConnectorError) as e2:  # a retry refuses to guess
        c.write("isg:XX_ORDERS/create_order", [{"ORDER_ID": 51}], idempotency_key="r4:t:0")
    assert e2.value.code == "UNCERTAIN_SUBMISSION" and len(sim.created) == 1
    c.write("isg:XX_ORDERS/create_order", [{"ORDER_ID": 51}], idempotency_key="r4:t:0", options={"on_uncertain": "resubmit"})  # explicit operator choice
    assert len(sim.created) == 2


def test_a_definitive_rejection_is_safe_to_retry(sim):
    c = conn(sim)
    sim.create_http.append(("reject", 400))
    with pytest.raises(ConnectorError) as e:
        c.write("isg:XX_ORDERS/create_order", [{"ORDER_ID": 61}], idempotency_key="r5:t:0")
    assert e.value.code == "HTTP_400" and c.reconcile("isg:XX_ORDERS/create_order", "r5:t:0") is False
    assert c.write("isg:XX_ORDERS/create_order", [{"ORDER_ID": 61}], idempotency_key="r5:t:0").written == 1 and len(sim.created) == 1


# ------------------------------------------------------------------ concurrent requests
def finalize(c, obj="request:ONT.OEOIMP", run="rq", **o):
    c.finalize_write(obj, options={"run_id": run, "target_id": "t", **FAST, **o})


def test_request_is_submitted_once_polled_and_its_outcome_recorded(sim, env):
    finalize(conn(sim), arguments=["204", None, "Y"], description="Import orders")
    assert len(sim.submissions) == 1 and sim.polls == 3
    s = sim.submissions[0]
    assert s["P_APPLICATION"] == "ONT" and s["P_PROGRAM"] == "OEOIMP" and s["P_ARGUMENTS"] == ["204", None, "Y"] and s["P_DESCRIPTION"] == "Import orders"
    res = json.loads(env.get("runs/rq/t/ebs/request-result.json"))
    assert (res["outcome"], res["status"], res["phase"], res["polls"]) == ("succeeded", "C", "C", 3) and res["catalog"] == {"version": "1", "overrides": "none"}
    finalize(conn(sim))  # a retry re-reports the recorded outcome: no second submission, no more polling
    assert len(sim.submissions) == 1 and sim.polls == 3


def test_request_error_and_warning_policies(sim, env):
    sim.plan = [("R", "R"), ("C", "E")]
    with pytest.raises(ConnectorError) as e:
        finalize(conn(sim), run="e1")
    assert e.value.code == "IMPORT_FAILED" and "ROW-DATA-LEAK" not in str(e.value)  # exceptions carry ids and statuses, never the program's free text
    assert "ROW-DATA-LEAK" in json.loads(env.get("runs/e1/t/ebs/request-result.json"))["message"]  # which is kept in the (permission-gated) run artifacts
    sim.plan = [("C", "G")]
    with pytest.raises(ConnectorError) as w:
        finalize(conn(sim), run="w1")
    assert "warnings are treated as failures" in str(w.value)
    finalize(conn(sim), run="w2", warning_policy="allow")
    assert json.loads(env.get("runs/w2/t/ebs/request-result.json"))["outcome"] == "warning"
    sim.plan = [("C", "X")]  # terminated
    with pytest.raises(ConnectorError):
        finalize(conn(sim), run="x1")


def test_timeout_leaves_the_request_running_and_a_retry_resumes_polling_it(sim, env):
    sim.plan = [("R", "R")] * 50 + [("C", "C")]
    with pytest.raises(ConnectorError) as e:
        finalize(conn(sim), run="t1", timeout_seconds=0)
    assert e.value.code == "JOB_TIMEOUT" and e.value.retryable and len(sim.submissions) == 1
    sim.jobs[sim.submissions[0]["id"]]["i"] = 60
    finalize(conn(sim), run="t1")
    assert len(sim.submissions) == 1  # resumed by polling the SAME request


def test_uncertain_submission_cases(sim, env):
    sim.submit_http.append(("accept_then_fail", 504))
    with pytest.raises(ConnectorError) as e:
        finalize(conn(sim), run="u1")
    assert e.value.code == "UNCERTAIN_SUBMISSION" and "View Requests" in str(e.value) and len(sim.submissions) == 1
    with pytest.raises(ConnectorError) as e2:
        finalize(conn(sim), run="u1")
    assert e2.value.code == "UNCERTAIN_SUBMISSION" and len(sim.submissions) == 1  # not resubmitted
    sim.submit_http.append(("accept_no_id", 200))
    with pytest.raises(ConnectorError) as e3:
        finalize(conn(sim), run="u2")
    assert e3.value.code == "UNCERTAIN_SUBMISSION"
    sim.submit_http.append(("reject", 400))  # a definitive rejection withdraws the intent: retrying is fine
    with pytest.raises(ConnectorError) as e4:
        finalize(conn(sim), run="u3")
    assert e4.value.code == "HTTP_400"
    finalize(conn(sim), run="u3")
    assert len(sim.submissions) == 3 and sim.submissions[-1]["P_PROGRAM"] == "OEOIMP"


def test_transient_poll_errors_are_retried_but_not_forever(sim):
    sim.status_http += [503, 503]
    finalize(conn(sim), run="p1")
    assert len(sim.submissions) == 1
    sim.status_http += [503] * 10
    with pytest.raises(ConnectorError):
        finalize(conn(sim), run="p2")


def test_request_needs_a_service_alias_and_simple_arguments(sim):
    with pytest.raises(ConnectorError) as e:
        finalize(conn(sim, request_service=""), run="c1")
    assert e.value.code == "INVALID_CONFIG"
    with pytest.raises(ConnectorError):
        finalize(conn(sim), run="c2", arguments=[{"a": 1}])
    assert not sim.submissions


def test_catalogue_override_adapts_to_a_different_installation(sim):
    ov = json.dumps({"request.submit": {"path": "/webservices/rest/{request_service}/submit_request/", "response": {"request_id_path": "OutputParameters.X_REQUEST_ID"}}})
    finalize(conn(sim, catalog_overrides=ov), run="o1")
    assert len(sim.submissions) == 1
    bad = json.dumps({"request.submit": {"response": {"request_id_path": "OutputParameters.NOPE"}}})
    with pytest.raises(ConnectorError) as e:
        finalize(conn(sim, catalog_overrides=bad), run="o2")
    assert e.value.code == "UNCERTAIN_SUBMISSION"  # the request was accepted but we cannot find its id: refuse to guess
    assert conn(sim).get_metadata()["actions"]["request.submit"]["verified"] is False


# ------------------------------------------------------------------ through the real engine
def test_engine_flow_reads_a_csv_writes_orders_then_chunks_are_exactly_once(tmp_path, sim):
    with open(tmp_path / "in.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["id", "who"])
        w.writeheader()
        w.writerows([{"id": str(i), "who": f"c{i}"} for i in range(1, 6)])
    reg = ConnectorRegistry()
    reg.register_type("csv", CsvConnector)
    reg.register_type("ebs", EbsConnector)
    reg.register_connection("files", ConnectionConfig(connector_type="csv", settings={"base_dir": str(tmp_path)}))
    reg.register_connection("ebs", ConnectionConfig(connector_type="ebs", settings=settings(sim)))
    flow = Flow(code="ord", chunk_size=2, nodes=[
        {"id": "s", "type": "source", "config": {"connection": "files", "object": "in.csv"}},
        {"id": "m", "type": "map", "config": {"mappings": [{"target": "ORDER_ID", "source": "id"}, {"target": "CUSTOMER", "source": "who"}]}},
        {"id": "t", "type": "target", "config": {"connection": "ebs", "object": "isg:XX_ORDERS/create_order"}}],
        edges=[{"source": "s", "target": "m"}, {"source": "m", "target": "t"}])
    ex = Executor(reg, Store())
    rid = ex.prepare(flow)
    res = ex.execute(rid)
    assert res.status == "SUCCEEDED" and res.targets["t"]["records_written"] == 5
    assert [x["ORDER_ID"] for x in sim.created] == ["1", "2", "3", "4", "5"]
    n = len(sim.created)
    ex.execute(rid)  # re-running a finished run applies nothing again
    assert len(sim.created) == n


def test_secure_agent_policy_checks_the_ebs_host(sim):
    from udi.agent.policy import AgentPolicy as Policy
    hosts, _ = Policy.destinations("ebs", {"base_url": "https://ebs.corp.local:4443"})
    assert hosts == [("ebs.corp.local", 4443)]

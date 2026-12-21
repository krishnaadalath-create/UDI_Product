"""Whole execution on a Secure Agent: real API + real agent over HTTP. The control plane runs under PRODUCTION egress rules, so it could not
have touched the source itself, and every control-plane table is scanned to prove no row data ever reached it."""
import csv
import json
import time
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from api_fake import FakeApi
from agent_env import LiveApi
from udi.agent import protocol as P
from udi.agent.execution import RunManager, local_errors, local_runs
from udi.agent.policy import PolicyDenied
from udi.agent.runtime import AgentRuntime
from udi.engine.store import Store, runs as runs_t
from udi.platform import agent_exec
from udi.sdk import ConnectorError
from udi.sdk.egress import EgressPolicy, set_policy_for_tests

TOKEN = "INTERNAL-API-TOKEN-7f3a9c1e"
CANARY = "CANARY-ROW-ZXQ"
DATA = [{"id": i, "name": f"{CANARY}-{i}", "salary": str(1000 + i)} for i in range(1, 9)]
OPTS = {"records_path": "data", "page_size": 2, "pagination": {"type": "offset"}}


@pytest.fixture
def api(tmp_path):
    set_policy_for_tests(EgressPolicy())  # production: the CONTROL PLANE may not reach loopback/private addresses
    a = LiveApi(tmp_path, allow_private_destinations=True, allow_http_destinations=True, agent_run_stale_seconds=3.0)
    yield a
    a.close()
    set_policy_for_tests(None)


def source(delay=0.0, data=None):
    rows = data if data is not None else DATA

    def h(r):
        if r.headers.get("authorization") != f"Bearer {TOKEN}":
            return 401, {}, {"error": "no"}
        time.sleep(delay)
        off, lim = int(r.query.get("offset", 0)), int(r.query.get("limit", 100))
        return 200, {}, {"data": rows[off:off + lim]}
    return FakeApi(h)


def db_dump(api) -> str:
    out = []
    with api.eng.connect() as c:
        for (t,) in c.execute(text("select name from sqlite_master where type='table'")).all():
            out += [str(tuple(r)) for r in c.execute(text(f'select * from "{t}"'))]
    return "\n".join(out)


def setup(api, tmp_path, src, *, rt=None, mappings=None, out_dir=None, **agent_over):
    """A flow crm(REST, agent-bound, credentials on the agent) -> csv written on the agent. Returns (agent, out_dir)."""
    out = out_dir or (tmp_path / "plant-out")
    out.mkdir(exist_ok=True)
    agent_over.setdefault("allow_execution", True)
    rt = rt or api.start_agent(tmp_path, secrets={"crm-token": TOKEN}, allowed_hosts=["127.0.0.0/8"], allowed_dirs=[str(out)], report_seconds=0.3, **agent_over)
    assert api.post("/connections", {"code": "crm", "name": "crm", "connector_type": "rest"}).status_code == 201
    r = api.put("/connections/crm/environments/DEV", {"settings": {"base_url": src.base, "auth_type": "bearer", "max_retries": "0"}, "agent_id": rt.agent_id, "secret_refs": {"token": "crm-token"}})
    assert r.status_code == 200, r.text
    assert api.post("/connections", {"code": "files", "name": "files", "connector_type": "csv"}).status_code == 201
    assert api.put("/connections/files/environments/DEV", {"settings": {"base_dir": str(out)}}).status_code == 200
    flow = {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": "crm", "object": "/employees", "options": OPTS}},
                                       {"id": "m", "type": "map", "config": {"mappings": mappings or [{"target": "id", "source": "id"}, {"target": "who", "expr": "upper(name)"}]}},
                                       {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}],
            "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    assert api.post("/flows", {"code": "sync", "name": "sync", "definition": flow}).status_code == 201
    assert api.post("/flows/sync/publish").status_code == 200
    assert api.post("/flows/sync/versions/1/deployments", {"environment": "DEV"}).status_code == 201
    return rt, out


def enable(api, rt):
    deadline = time.time() + 10
    while time.time() < deadline:  # the agent reports its consent in its next heartbeat
        r = api.put("/environments/DEV/agent-execution", {"agent_id": rt.agent_id})
        if r.status_code == 200:
            return r
        time.sleep(0.3)
    raise AssertionError(r.text)


def start(api, flow="sync"):
    return api.post("/executions", {"flow": flow, "version": 1, "environment": "DEV"})


def wait(api, run_id, until=("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED"), timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = api.get(f"/executions/{run_id}").json()
        if r["status"] in until:
            return r
        time.sleep(0.3)
    raise AssertionError(f"run stuck in {r['status']}: {r}")


def read_csv(p):
    with open(p, newline="") as f:
        return list(csv.DictReader(f))


# ================================================================== the headline
def test_whole_execution_runs_on_the_agent_and_no_row_data_reaches_the_control_plane(api, tmp_path):
    src = source()
    rt, out = setup(api, tmp_path, src)
    enable(api, rt)
    r = start(api)
    assert r.status_code == 202, r.text
    run = wait(api, r.json()["id"])
    assert run["status"] == "SUCCEEDED" and run["agent"]["name"] == "plant-1" and run["targets"]["t"]["records_written"] == 8
    rows = read_csv(out / "out.csv")  # written by the agent, on the agent's disk
    assert [x["who"] for x in rows] == [f"{CANARY}-{i}".upper() for i in range(1, 9)]
    # the control plane was not allowed to reach the source, and the data is nowhere in its storage or API
    seen = db_dump(api) + json.dumps([api.get(p).json() for p in ("/connections", "/audit", f"/executions/{run['id']}", f"/executions/{run['id']}/errors", "/executions", "/agents", f"/agents/{rt.agent_id}/activity")], default=str)
    assert CANARY not in seen and CANARY.upper() not in seen and TOKEN not in seen
    assert "run_flow" in seen and "crm-token" in seen  # what the control plane DID send: the flow, the connection settings and the secret NAME
    assert src.requests and all(q.headers["authorization"] == f"Bearer {TOKEN}" for q in src.requests)
    # the run is also on the agent, locally, with its checkpoints
    assert [x["id"] for x in local_runs(rt.runs.db_path)] == [run["id"]] and local_runs(rt.runs.db_path)[0]["status"] == "SUCCEEDED"
    acts = [a["action"] for a in api.get("/audit?limit=50").json()["items"]]
    assert "execution.start" in acts


def test_listing_shows_where_each_execution_ran(api, tmp_path):
    src = source()
    rt, _ = setup(api, tmp_path, src)
    enable(api, rt)
    wait(api, start(api).json()["id"])
    assert api.get("/executions").json()["items"][0]["agent"] == "plant-1"
    assert api.http.delete("/environments/DEV/agent-execution", headers=api.admin).status_code == 200
    assert api.http.delete("/environments/DEV/agent-execution", headers=api.admin).status_code == 404  # already cleared


# ================================================================== consent and configuration
def test_both_the_administrator_and_the_agent_must_consent(api, tmp_path):
    src = source()
    out = tmp_path / "o"; out.mkdir()
    no = api.start_agent(tmp_path, "plant-no", allowed_dirs=[str(out)], allowed_hosts=["127.0.0.0/8"])  # no allow_execution in its own config
    time.sleep(1.5)
    r = api.put("/environments/DEV/agent-execution", {"agent_id": no.agent_id})
    assert r.status_code == 409 and r.json()["error"]["code"] == "AGENT_NOT_ENABLED"
    yes = api.start_agent(tmp_path, "plant-yes", allow_execution=True, allowed_dirs=[str(out)], allowed_hosts=["127.0.0.0/8"])
    des = api.user("dana@acme.com", "Designer")
    time.sleep(1.5)
    assert api.put("/environments/DEV/agent-execution", {"agent_id": yes.agent_id}, headers=des).status_code == 403  # env.manage
    assert api.put("/environments/DEV/agent-execution", {"agent_id": "nope"}).status_code == 404
    ok = enable(api, yes).json()
    assert ok["enabled"] is True and ok["agent"]["name"] == "plant-yes" and ok["agent"]["allows_execution"] is True and ok["can_manage"] is True
    assert api.get("/environments/DEV/agent-execution", headers=des).json()["can_manage"] is False
    assert api.post(f"/agents/{yes.agent_id}/revoke").status_code == 200
    assert api.put("/environments/PROD/agent-execution", {"agent_id": yes.agent_id}).status_code == 409  # revoked
    acts = [a["action"] for a in api.get("/audit?limit=50").json()["items"]]
    assert "env.agent_execution_set" in acts


def test_an_agent_that_has_not_consented_locally_refuses_even_if_the_control_plane_points_at_it(api, tmp_path):
    src = source()
    rt, out = setup(api, tmp_path, src, allow_execution=False)  # NOT enabled in agent.json
    with api.eng.begin() as c:  # the control plane's setting is changed behind the API's back: the agent's own consent must still hold
        c.execute(text("update environments set execution_policy=:p where code='DEV'"), {"p": json.dumps({"agent_execution": {"agent_id": rt.agent_id}})})
    run = wait(api, start(api).json()["id"])
    assert run["status"] == "FAILED" and "POLICY_DENIED" in run["error"] and "allow_execution" in run["error"]
    assert not (out / "out.csv").exists() and src.requests == []  # nothing was read or written


def test_the_agents_local_policy_is_checked_for_every_connection_before_anything_runs(api, tmp_path):
    src = source()
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir()
    rt = api.start_agent(tmp_path, secrets={"crm-token": TOKEN}, allowed_hosts=["127.0.0.0/8"], allowed_dirs=[str(elsewhere)], allow_execution=True)  # the output dir is NOT allowed
    rt, out = setup(api, tmp_path, src, rt=rt)
    enable(api, rt)
    run = wait(api, start(api).json()["id"])
    assert run["status"] == "FAILED" and "POLICY_DENIED" in run["error"] and "local policy" in run["error"]
    assert src.requests == [] and not (out / "out.csv").exists()  # refused BEFORE the source was touched


def test_connections_with_control_plane_credentials_cannot_run_on_an_agent(api, tmp_path):
    src = source()
    rt, out = setup(api, tmp_path, src)
    assert api.post("/connections", {"code": "vaulted", "name": "v", "connector_type": "rest"}).status_code == 201
    assert api.put("/connections/vaulted/environments/DEV", {"settings": {"base_url": src.base}, "secrets": {"token": "stored-in-control-plane"}}).status_code == 200
    flow = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "vaulted", "object": "/employees", "options": OPTS}},
                      {"id": "t", "type": "target", "config": {"connection": "files", "object": "v.csv"}}], "edges": [{"source": "s", "target": "t"}]}
    assert api.post("/flows", {"code": "vaulted_flow", "name": "v", "definition": flow}).status_code == 201
    assert api.post("/flows/vaulted_flow/publish").status_code == 200
    assert api.post("/flows/vaulted_flow/versions/1/deployments", {"environment": "DEV"}).status_code == 201
    enable(api, rt)
    r = start(api, "vaulted_flow")
    assert r.status_code == 409 and r.json()["error"]["code"] == "AGENT_EXEC_SECRETS"  # refused at start: no run row, nothing sent
    assert api.get("/executions").json()["items"] == []


def test_an_offline_agent_fails_fast_at_start_with_a_clear_reason(api, tmp_path):
    src = source()
    rt, _ = setup(api, tmp_path, src)
    enable(api, rt)
    rt.stop(); time.sleep(0.5)
    with api.eng.begin() as c:
        c.execute(text("update secure_agents set last_heartbeat=:t"), {"t": datetime.utcnow() - timedelta(minutes=10)})
    r = start(api)
    assert r.status_code == 409 and r.json()["error"]["code"] == "AGENT_OFFLINE"
    assert api.get("/executions").json()["items"] == []


# ================================================================== what the control plane is told
def test_rejected_records_stay_on_the_agent_the_control_plane_sees_only_counts(api, tmp_path):
    src = source()
    bad = [{"id": i, "name": f"{CANARY}-{i}", "salary": ("oops" if i in (3, 5) else str(1000 + i))} for i in range(1, 9)]
    src.close()
    src = source(data=bad)
    rt, out = setup(api, tmp_path, src, mappings=[{"target": "id", "source": "id"}, {"target": "pay", "expr": "int(salary) * 2"}])
    enable(api, rt)
    run = wait(api, start(api).json()["id"])
    assert run["status"] in ("SUCCEEDED", "PARTIAL_SUCCESS") and run["targets"]["t"]["records_failed"] == 2 and run["targets"]["t"]["records_written"] == 6
    errs = api.get(f"/executions/{run['id']}/errors").json()
    assert errs["on_agent"] is True and [(e["code"], e["node_id"]) for e in errs["items"]] == [("MAP_EVAL", "m")]
    e = errs["items"][0]
    assert e["payload"] is None and e["record_key"] == "(on the agent)" and "stay on the agent" in e["message"] and "2 record(s)" in e["message"]
    assert "oops" not in db_dump(api) and CANARY not in db_dump(api)
    local = local_errors(rt.runs.db_path, run["id"])  # the details exist ONLY here
    assert len(local) == 2 and any("oops" in (x["payload"] or "") for x in local)


def test_error_text_is_withheld_by_default_and_shared_only_when_the_agent_owner_allows_it(api, tmp_path):
    src = source()
    rt, out = setup(api, tmp_path, src)
    api.put("/connections/files/environments/DEV", {"settings": {"base_dir": str(out / "nope")}})  # target directory does not exist -> target fails
    enable(api, rt)
    run = wait(api, start(api).json()["id"])
    assert run["status"] == "FAILED"
    err = run["targets"]["t"]["error"]
    assert err and ":" not in err and len(err) < 60  # exception class only: driver text can echo values from the data
    # an agent whose owner opts in shares the (credential-redacted) message
    api2 = api
    rt2 = api2.start_agent(tmp_path, "plant-verbose", secrets={"crm-token": TOKEN}, allowed_hosts=["127.0.0.0/8"], allowed_dirs=[str(out)], allow_execution=True,
                           report_seconds=0.3, report_error_messages=True)
    api2.put("/connections/crm/environments/DEV", {"settings": {"base_url": src.base, "auth_type": "bearer", "max_retries": "0"}, "agent_id": rt2.agent_id, "secret_refs": {"token": "crm-token"}})
    enable(api2, rt2)
    run2 = wait(api2, start(api2).json()["id"])
    assert run2["status"] == "FAILED" and ":" in run2["targets"]["t"]["error"] and len(run2["targets"]["t"]["error"]) > 20


# ================================================================== control, recovery
def test_pause_resume_and_cancel_work_across_the_agent_boundary(api, tmp_path):
    src = source(delay=0.35)  # 4 pages x 0.35 s: long enough to interrupt
    rt, out = setup(api, tmp_path, src)
    enable(api, rt)
    rid = start(api).json()["id"]
    wait(api, rid, until=("RUNNING",))
    assert api.post(f"/executions/{rid}/pause").status_code == 202
    paused = wait(api, rid, until=("PAUSED", "SUCCEEDED"))
    assert paused["status"] == "PAUSED"  # observed by the agent at a chunk boundary
    written = paused["targets"]["t"]["records_written"]
    time.sleep(1.2)
    assert api.get(f"/executions/{rid}").json()["targets"]["t"]["records_written"] == written  # really stopped
    assert api.post(f"/executions/{rid}/resume").status_code == 202
    done = wait(api, rid)
    assert done["status"] == "SUCCEEDED" and done["targets"]["t"]["records_written"] == 8
    assert sorted(int(x["id"]) for x in read_csv(out / "out.csv")) == list(range(1, 9))  # no gaps, no duplicates after pause/resume
    rid2 = start(api).json()["id"]
    wait(api, rid2, until=("RUNNING",))
    assert api.post(f"/executions/{rid2}/cancel").status_code == 202
    assert wait(api, rid2, until=("CANCELLED", "SUCCEEDED"))["status"] == "CANCELLED"


def test_an_agent_that_stops_mid_run_is_failed_by_the_sweeper_and_retry_resumes_from_its_checkpoints(api, tmp_path):
    src = source(delay=0.5)  # slow enough to stop in the middle
    rt, out = setup(api, tmp_path, src)
    enable(api, rt)
    rid = start(api).json()["id"]
    t0 = time.time()
    while time.time() - t0 < 30 and api.get(f"/executions/{rid}").json()["targets"]["t"]["records_written"] < 2:
        time.sleep(0.2)
    assert api.get(f"/executions/{rid}").json()["targets"]["t"]["records_written"] >= 2
    rt.stop()  # the agent goes away mid-run
    time.sleep(0.5)
    time.sleep(3.6)  # longer than agent_run_stale_seconds (3 s)
    lost = api.get(f"/executions/{rid}").json()  # lazy sweep on read
    assert lost["status"] == "FAILED" and "AGENT_LOST" in lost["error"] and "Retry" in lost["error"]
    written_before = lost["targets"]["t"]["records_written"]
    assert 0 < written_before < 8
    fresh = api.restart_agent(rt)  # the same agent identity and the same local run database come back
    deadline = time.time() + 15
    while time.time() < deadline and api.post(f"/executions/{rid}/retry").status_code != 202:
        time.sleep(0.5)
    done = wait(api, rid)
    assert done["status"] == "SUCCEEDED" and done["targets"]["t"]["records_written"] == 8
    assert sorted(int(x["id"]) for x in read_csv(out / "out.csv")) == list(range(1, 9))  # complete, each exactly once
    assert fresh.runs.db_path == rt.runs.db_path


# ================================================================== the report endpoint is not a back door
def signed_post(api, rt, path, body):
    raw = json.dumps(body, separators=(",", ":")).encode()
    h = {**P.sign_request(rt.priv, rt.agent_id, "POST", "/api/v1" + path, raw), "Content-Type": "application/json"}  # the signature covers the full request path
    return api.http.post(path, content=raw, headers=h)


def test_reports_are_authenticated_scoped_to_the_agents_own_runs_and_cannot_carry_data(api, tmp_path):
    src = source()
    rt, out = setup(api, tmp_path, src)
    enable(api, rt)
    run = wait(api, start(api).json()["id"])
    other = api.start_agent(tmp_path, "plant-2", allow_execution=True)
    assert api.http.post("/agent/run-report", json={"run_id": run["id"], "status": "FAILED"}).status_code == 401  # unsigned
    assert signed_post(api, other, "/agent/run-report", {"run_id": run["id"], "status": "FAILED"}).status_code == 404  # another agent's run
    assert signed_post(api, rt, "/agent/run-report", {"run_id": "no-such-run", "status": "RUNNING"}).status_code == 404
    assert signed_post(api, rt, "/agent/run-report", {"run_id": run["id"], "status": "EXPLODED"}).status_code == 422
    late = signed_post(api, rt, "/agent/run-report", {"run_id": run["id"], "status": "FAILED", "error": "late"})  # the run is already settled
    assert late.status_code == 200 and late.json()["accepted"] is False
    assert api.get(f"/executions/{run['id']}").json()["status"] == "SUCCEEDED"
    # a run of ANOTHER organisation is invisible to this agent
    with api.eng.begin() as c:
        c.execute(text("update execution_runs set org_id='someone-else'"))
    assert signed_post(api, rt, "/agent/run-report", {"run_id": run["id"], "status": "RUNNING"}).status_code == 404


def test_a_report_can_only_ever_store_counts_even_if_a_hostile_agent_tries_to_send_records(api, tmp_path):
    src = source()
    rt, _ = setup(api, tmp_path, src)
    enable(api, rt)
    run = wait(api, start(api).json()["id"])
    with api.eng.begin() as c:  # reopen the run so a report is accepted
        c.execute(text("update execution_runs set status='RUNNING', finished_at=null"))
    hostile = {"run_id": run["id"], "status": "RUNNING", "targets": {"t": {"status": "RUNNING", "records_written": -5, "records_failed": 1, "attempts": 1, "error": "token: SECRET-TOKEN-9988"}},
               "errors": [{"target": "t", "node": "m", "code": "MAP_EVAL", "severity": "error", "count": 3, "message": "CANARY-LEAK", "payload": {"ssn": "123-45-6789"}, "record_key": "k1"}]}
    assert signed_post(api, rt, "/agent/run-report", hostile).status_code == 200
    dump = db_dump(api)
    assert "CANARY-LEAK" not in dump and "123-45-6789" not in dump and "SECRET-TOKEN-9988" not in dump  # payload/message/key fields are not stored; credential text is redacted
    t = api.get(f"/executions/{run['id']}").json()["targets"]["t"]
    assert t["records_written"] == 0  # negative counters are clamped


# ================================================================== units
class _Rt:
    def __init__(self, cfg, tmp):
        self.cfg = {"private_key_file": str(tmp / "agent.key"), **cfg}


def test_run_manager_refuses_when_disabled_and_is_idempotent_and_bounded(tmp_path):
    ins = {"args": {"run_id": "run-aaaa-1111", "connections": {}, "flow": {"code": "x", "version": 1, "nodes": [], "edges": []}}}
    with pytest.raises(PolicyDenied, match="allow_execution"):
        RunManager(_Rt({}, tmp_path)).accept(ins)
    rm = RunManager(_Rt({"allow_execution": True, "max_parallel_runs": 1}, tmp_path))
    rm._active["busy-run-0001"] = object()  # type: ignore[assignment]
    assert rm.accept({"args": {"run_id": "busy-run-0001"}}) == {"accepted": True, "already": True}  # a redelivered instruction
    with pytest.raises(ConnectorError) as e:
        rm.accept(ins)
    assert e.value.code == "AGENT_BUSY" and e.value.retryable is True
    with pytest.raises(ConnectorError) as e2:
        rm.accept({"args": {"run_id": "../../evil"}})
    assert e2.value.code == "INVALID_RUN"


def _store_with(tmp_path):
    st = Store(f"sqlite:///{tmp_path / 's.db'}")

    def mk(status, agent="ag1", rep=None):
        rid = st.create_run("f", 1, "{}", ["t"], environment_code="DEV", org_id="o")
        with st.engine.begin() as c:
            c.execute(runs_t.update().where(runs_t.c.id == rid).values(status=status, agent_id=agent, last_report_at=rep))
        return rid
    return st, mk


def test_sweeper_fails_only_stale_agent_runs_that_were_actually_handed_over(tmp_path):
    st, mk = _store_with(tmp_path)
    now = datetime(2026, 1, 1, 12, 0, 0)
    stale, fresh = mk("RUNNING", rep=now - timedelta(seconds=500)), mk("RUNNING", rep=now - timedelta(seconds=5))
    never_handed = mk("QUEUED", rep=None)  # still waiting for a worker: silence means nothing yet
    handed_silent = mk("QUEUED", rep=now - timedelta(seconds=500))
    local = mk("RUNNING", agent=None, rep=None)  # a control-plane run: not this sweeper's business
    done = mk("SUCCEEDED", rep=now - timedelta(seconds=500))
    paused = mk("PAUSED", rep=now - timedelta(seconds=500))  # a paused run is quiet by design
    failed = agent_exec.sweep(st.engine, st, stale_seconds=180, now=now)
    assert sorted(failed) == sorted([stale, handed_silent])
    for rid in (fresh, never_handed, local, done, paused):
        assert st.run_info(rid)["status"] in ("RUNNING", "QUEUED", "SUCCEEDED", "PAUSED") and rid not in failed
    assert st.run_info(stale)["status"] == "FAILED" and "AGENT_LOST" in st.run_info(stale)["error"]
    assert agent_exec.sweep(st.engine, st, stale_seconds=180, now=now) == []  # idempotent


def test_requeueing_a_run_clears_its_report_clock_so_a_retry_is_not_swept_before_it_is_handed_over(tmp_path):
    st, mk = _store_with(tmp_path)
    rid = mk("FAILED", rep=datetime(2020, 1, 1))
    st.set_run_status(rid, "QUEUED")
    assert st.run_info(rid)["last_report_at"] is None and agent_exec.sweep(st.engine, st, stale_seconds=1) == []


def test_apply_report_rules(tmp_path):
    st, mk = _store_with(tmp_path)
    rid = mk("QUEUED")
    run = st.run_info(rid)
    res = agent_exec.apply_report(st, run, {"status": "RUNNING", "targets": {"t": {"status": "RUNNING", "records_written": 3, "records_failed": 0, "attempts": 1}, "ghost": {"status": "RUNNING"}}})
    assert res == {"accepted": True, "control": None, "started": True, "finished": False}
    st.set_control(rid, "PAUSE")
    assert agent_exec.apply_report(st, run, {"status": "RUNNING"})["control"] == "PAUSE"
    fin = agent_exec.apply_report(st, run, {"status": "PARTIAL_SUCCESS", "errors": [{"target": "t", "node": "m", "code": "X", "count": 2}, {"target": "zz", "node": "m", "code": "Y", "count": 9}]})
    assert fin["finished"] is True and [e["code"] for e in st.errors_for(rid)] == ["X"]  # unknown target dropped
    assert agent_exec.apply_report(st, run, {"status": "RUNNING"})["accepted"] is False  # settled
    with pytest.raises(agent_exec.AgentExecError):
        agent_exec.apply_report(st, st.run_info(mk("QUEUED")), {"status": "NOPE"})


def test_an_agent_older_than_the_feature_cannot_be_assigned_or_started_on(api, tmp_path, monkeypatch):
    import udi.agent.runtime as agent_runtime
    monkeypatch.setattr(agent_runtime, "AGENT_VERSION", "1.0.5")  # an agent build from before whole executions existed
    src = source()
    rt, _ = setup(api, tmp_path, src)
    time.sleep(1.5)
    r = api.put("/environments/DEV/agent-execution", {"agent_id": rt.agent_id})
    assert r.status_code == 409 and r.json()["error"]["code"] == "AGENT_OUTDATED"
    with api.eng.begin() as c:  # and if the environment points at it anyway, starting is refused before a run exists
        c.execute(text("update environments set execution_policy=:p where code='DEV'"), {"p": json.dumps({"agent_execution": {"agent_id": rt.agent_id}})})
    s = start(api)
    assert s.status_code == 409 and s.json()["error"]["code"] == "AGENT_OUTDATED"
    assert api.get("/executions").json()["items"] == []

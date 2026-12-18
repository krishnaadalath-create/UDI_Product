"""Secure Agent end to end: real API + real agent over HTTP; the control plane runs under PRODUCTION egress rules."""
import csv
import json
import os
import time
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from api_fake import FakeApi
from agent_env import LiveApi
from net_fakes import Receiver
from udi.agent import protocol as P
from udi.agent import remote as remote_mod
from udi.agent.policy import LocalSecrets
from udi.notifications.service import Dispatcher
from udi.platform import models as m
from udi.sdk.egress import EgressPolicy, set_policy_for_tests

TOKEN = "INTERNAL-API-TOKEN-7f3a9c1e"
DATA = [{"id": i, "name": f"emp{i}", "dept": {"code": f"D{i % 2}"}} for i in range(1, 8)]


@pytest.fixture
def api(tmp_path):
    set_policy_for_tests(EgressPolicy())  # production: loopback/private denied FOR THE CONTROL PLANE
    a = LiveApi(tmp_path, allow_private_destinations=True, allow_http_destinations=True)
    yield a
    a.close()
    set_policy_for_tests(None)


@pytest.fixture
def internal():
    def h(r):
        if r.headers.get("authorization") != f"Bearer {TOKEN}":
            return 401, {}, {"error": "no"}
        off, lim = int(r.query.get("offset", 0)), int(r.query.get("limit", 100))
        return 200, {}, {"data": DATA[off:off + lim]}
    s = FakeApi(h)
    yield s
    s.close()


def db_dump(api) -> str:
    out = []
    with api.eng.connect() as c:
        for (t,) in c.execute(text("select name from sqlite_master where type='table'")).all():
            out += [str(tuple(r)) for r in c.execute(text(f'select * from "{t}"'))]
    return "\n".join(out)


def conn(api, code, ctype, settings, agent=None, refs=None, secrets=None):
    assert api.post("/connections", {"code": code, "name": code, "connector_type": ctype}).status_code == 201
    body = {"settings": settings}
    if agent:
        body.update(agent_id=agent.agent_id, secret_refs=refs or {})
    if secrets:
        body["secrets"] = secrets
    r = api.put(f"/connections/{code}/environments/DEV", body)
    assert r.status_code == 200, r.text


def deploy(api, code, flow):
    assert api.post("/flows", {"code": code, "name": code, "definition": flow}).status_code == 201
    assert api.post(f"/flows/{code}/publish").status_code == 200
    assert api.post(f"/flows/{code}/versions/1/deployments", {"environment": "DEV"}).status_code == 201


def run(api, code):
    return api.post("/executions", {"flow": code, "version": 1, "environment": "DEV"}).json()


def read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


# ================================================================== the headline: reach what the control plane cannot
def test_agent_reaches_an_internal_api_the_control_plane_cannot_and_the_token_never_leaves_the_customer(api, internal, tmp_path):
    files = tmp_path / "cp-files"; files.mkdir()
    rt = api.start_agent(tmp_path, secrets={"crm-token": TOKEN}, allowed_hosts=["127.0.0.0/8"])
    settings = {"base_url": internal.base, "auth_type": "bearer", "max_retries": "0", "test_path": "/health"}
    conn(api, "direct", "rest", {"base_url": internal.base, "max_retries": "0", "test_path": "/health"})  # NOT bound to an agent: the control plane itself must connect
    conn(api, "crm", "rest", settings, agent=rt, refs={"token": "crm-token"})
    conn(api, "files", "csv", {"base_dir": str(files)})
    d = api.post("/connections/direct/test?environment=DEV").json()
    assert d["ok"] is False and "EGRESS_DENIED" in d["message"] and internal.requests == []  # contrast: the control plane is blocked
    t = api.post("/connections/crm/test?environment=DEV").json()
    assert t["ok"] is True and internal.requests[-1].headers["authorization"] == f"Bearer {TOKEN}"  # the AGENT added the credential
    opts = {"records_path": "data", "page_size": 3, "pagination": {"type": "offset"}}
    sch = api.post("/connections/crm/discover", {"environment": "DEV", "object": "/employees", "options": opts}).json()
    assert {f["name"] for f in sch["fields"]} == {"id", "name", "dept_code"}
    flow = {"chunk_size": 4, "nodes": [{"id": "s", "type": "source", "config": {"connection": "crm", "object": "/employees", "options": opts}},
                                       {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"}, {"target": "who", "expr": "upper(name)"}]}},
                                       {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}],
            "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    pv = api.post("/flows/preview", {"definition": flow, "environment": "DEV", "node": "m", "limit": 3}).json()
    assert [r["who"] for r in pv["rows"]] == ["EMP1", "EMP2", "EMP3"] and pv["rows_in_sample"] == 7
    deploy(api, "crm_sync", flow)
    res = run(api, "crm_sync")
    assert res["status"] == "SUCCEEDED" and res["targets"]["t"]["records_written"] == 7
    assert [r["who"] for r in read_csv(files / "out.csv")] == [f"EMP{i}" for i in range(1, 8)]
    # the secret exists ONLY on the agent: not in any table, not in any API response, not in the audit trail
    everything = db_dump(api) + json.dumps([api.get(p).json() for p in ("/connections", "/audit", f"/executions/{res['id']}", "/agents", f"/agents/{rt.agent_id}/activity")], default=str)
    assert TOKEN not in everything and "crm-token" in everything  # the secret NAME is visible, the VALUE never
    assert rt._sessions == {}  # read sessions were released


def test_agent_write_survives_a_crash_between_applying_a_chunk_and_reporting_it_without_duplicates(api, tmp_path, monkeypatch):
    monkeypatch.setitem(remote_mod.OP_TIMEOUTS, "write", 4.0)
    monkeypatch.setitem(remote_mod.OP_TIMEOUTS, "reconcile", 3.0)
    monkeypatch.setitem(remote_mod.OP_TIMEOUTS, "prepare_write", 3.0)
    plant = tmp_path / "plant"; plant.mkdir()
    src = tmp_path / "cp"; src.mkdir()
    with open(src / "in.csv", "w", newline="") as f:
        w = csv.writer(f); w.writerow(["id", "name"]); [w.writerow([i, f"n{i}"]) for i in range(1, 7)]
    rt = api.start_agent(tmp_path, allowed_dirs=[str(plant)], allowed_hosts=[])
    conn(api, "cp_files", "csv", {"base_dir": str(src)})
    conn(api, "plant_files", "csv", {"base_dir": str(plant)}, agent=rt)
    state = {"writes": 0, "drop": False}
    orig_exec, orig_post = rt._execute, rt._post

    def exec_wrap(op, ctype, settings, a, fields):
        out = orig_exec(op, ctype, settings, a, fields)  # the chunk IS applied on the agent...
        if op == "write":
            state["writes"] += 1
            state["drop"] = state["writes"] == 2
        return out

    def post_wrap(path, obj, timeout=60.0):
        if state["drop"] and path.endswith("/agent/result"):
            rt.stop()  # ...but the agent dies before it can report it
            raise RuntimeError("simulated crash before the result was reported")
        return orig_post(path, obj, timeout)
    rt._execute, rt._post = exec_wrap, post_wrap
    flow = {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": "cp_files", "object": "in.csv"}},
                                       {"id": "t", "type": "target", "config": {"connection": "plant_files", "object": "out.csv"}}],
            "edges": [{"source": "s", "target": "t"}]}
    deploy(api, "to_plant", flow)
    first = run(api, "to_plant")
    assert first["status"] == "FAILED" and any(c in first["targets"]["t"]["error"] for c in ("AGENT_TIMEOUT", "did not finish", "did not pick up", "offline"))
    assert [r["id"] for r in read_csv(plant / "out.csv")] == ["1", "2", "3", "4"]  # chunk 1 IS on the agent's disk although it was never reported
    fresh = api.restart_agent(rt)
    again = api.post(f"/executions/{first['id']}/retry", {})
    assert again.status_code == 202 and again.json()["status"] == "SUCCEEDED", again.text
    out = read_csv(plant / "out.csv")
    assert [r["id"] for r in out] == ["1", "2", "3", "4", "5", "6"] and fresh is not rt  # every row exactly once; chunk 1 was reconciled, not rewritten
    assert "out.csv" in os.listdir(plant)


def test_an_offline_agent_fails_fast_with_a_retryable_error_and_the_run_resumes_when_it_returns(api, tmp_path):
    plant = tmp_path / "plant"; plant.mkdir()
    src = tmp_path / "cp"; src.mkdir()
    (src / "in.csv").write_text("id\n1\n2\n3\n")
    rt = api.start_agent(tmp_path, allowed_dirs=[str(plant)], allowed_hosts=[])
    conn(api, "cp_files", "csv", {"base_dir": str(src)})
    conn(api, "plant_files", "csv", {"base_dir": str(plant)}, agent=rt)
    deploy(api, "plant_p", {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": "cp_files", "object": "in.csv"}},
                                                {"id": "t", "type": "target", "config": {"connection": "plant_files", "object": "out.csv"}}],
                      "edges": [{"source": "s", "target": "t"}]})
    rt.stop()
    time.sleep(1.5)
    with Session(api.eng) as db:  # its last heartbeat is long past
        db.get(m.SecureAgent, rt.agent_id).last_heartbeat = datetime.utcnow() - timedelta(minutes=10)
        db.commit()
    t0 = time.time()
    res = run(api, "plant_p")
    assert res["status"] == "FAILED" and "offline" in res["targets"]["t"]["error"] and time.time() - t0 < 6  # fast, not a 5-minute hang
    assert [a["online"] for a in api.get("/agents").json()["items"]] == [False]
    api.restart_agent(rt)
    r2 = api.post(f"/executions/{res['id']}/retry", {})
    assert r2.json()["status"] == "SUCCEEDED" and [r["id"] for r in read_csv(plant / "out.csv")] == ["1", "2", "3"]


# ================================================================== a hostile or mistaken control plane
def signed(api, rt, **over):
    ins = {"id": str(uuid.uuid4()), "agent_id": rt.agent_id, "op": "test_connection", "ctype": "rest", "settings": {"base_url": "http://127.0.0.1:9"},
           "secret_refs": {}, "args": {}, "iat": int(time.time()), "exp": int(time.time()) + 60, **over}
    return json.dumps({"i": ins, "sig": P.sign_instruction(api.server_priv, ins)})


def test_the_agents_local_policy_overrides_whatever_the_control_plane_asks(api, tmp_path):
    ok_dir, bad_dir = tmp_path / "ok", tmp_path / "bad"
    ok_dir.mkdir(); bad_dir.mkdir()
    class Spy(LocalSecrets):
        calls = 0

        def get(self, name):
            Spy.calls += 1
            return super().get(name)
    rt = api.start_agent(tmp_path, start=False, allowed_types=["rest", "csv"], allowed_hosts=["127.0.0.1"], allowed_dirs=[str(ok_dir)], secrets={"tok": "S"})
    rt.secrets = Spy(rt.cfg["secrets_file"])
    cases = {
        "type not allowed": signed(api, rt, ctype="sftp", settings={"host": "127.0.0.1"}),
        "host not on the allowlist": signed(api, rt, settings={"base_url": "http://127.0.0.2:80"}),
        "cloud metadata": signed(api, rt, settings={"base_url": "http://169.254.169.254/latest"}),
        "a second URL smuggled in": signed(api, rt, settings={"base_url": "http://127.0.0.1:9", "token_url": "http://evil.example.com/t"}),
        "directory outside the allowed ones": signed(api, rt, ctype="csv", settings={"base_dir": str(bad_dir)}),
        "path traversal out of the allowed dir": signed(api, rt, ctype="csv", settings={"base_dir": str(ok_dir / ".." / "bad")}),
        "the control plane's own 'remote' type": signed(api, rt, ctype="remote", settings={"_agent_id": "x"}),
        "an unsupported operation": signed(api, rt, ctype="csv", op="exec", settings={"base_dir": str(ok_dir)}),
    }
    for why, payload in cases.items():
        out = rt.handle(payload)
        assert out["ok"] is False and out["error"]["code"] == "POLICY_DENIED" and not out["error"]["retryable"], why
    # a forbidden destination is refused BEFORE any credential is read
    rt.handle(signed(api, rt, settings={"base_url": "http://127.0.0.2:80"}, secret_refs={"token": "tok"}))
    assert Spy.calls == 0
    allowed = rt.handle(signed(api, rt, ctype="csv", op="prepare_write", settings={"base_dir": str(ok_dir)}, args={"object": "x.csv"}))
    assert allowed["ok"] is True  # control: the same machinery does run permitted work


def test_forged_misaddressed_expired_and_replayed_instructions_are_refused(api, tmp_path):
    d = tmp_path / "d"; d.mkdir()
    rt = api.start_agent(tmp_path, start=False, allowed_types=["csv"], allowed_dirs=[str(d)])
    good = dict(ctype="csv", op="prepare_write", settings={"base_dir": str(d)}, args={"object": "x.csv"})
    assert rt.handle(signed(api, rt, **good))["ok"]
    forged_key = P.generate_keypair()[0]
    ins = {"id": str(uuid.uuid4()), "agent_id": rt.agent_id, "op": "prepare_write", "ctype": "csv", "settings": {"base_dir": str(d)}, "secret_refs": {}, "args": {"object": "x.csv"},
           "iat": int(time.time()), "exp": int(time.time()) + 60}
    refusals = {
        "signed by someone else": json.dumps({"i": ins, "sig": P.sign_instruction(forged_key, ins)}),
        "tampered after signing": json.dumps({"i": {**json.loads(signed(api, rt, **good))["i"], "args": {"object": "../../etc/passwd"}}, "sig": json.loads(signed(api, rt, **good))["sig"]}),
        "addressed to another agent": signed(api, rt, agent_id="some-other-agent", **good),
        "expired": signed(api, rt, exp=int(time.time()) - 5, **good),
        "not JSON": "garbage", "missing signature": json.dumps({"i": ins}),
    }
    for why, payload in refusals.items():
        out = rt.handle(payload)
        assert out["ok"] is False and out["error"]["code"] in ("POLICY_DENIED", "AGENT_ERROR"), why
    same = signed(api, rt, **good)
    assert rt.handle(same)["ok"] is True
    again = rt.handle(same)  # the identical instruction a second time (a replay by a proxy)
    assert again["ok"] is False and "replay" in again["error"]["message"]


def test_a_secret_the_agent_does_not_have_is_a_clear_non_retryable_error(api, tmp_path):
    rt = api.start_agent(tmp_path, start=False, allowed_types=["rest"], allowed_hosts=["127.0.0.1"], secrets={})
    out = rt.handle(signed(api, rt, secret_refs={"token": "not-defined-here"}))
    assert out["ok"] is False and out["error"]["code"] == "SECRET_MISSING" and "'not-defined-here' is not defined on this agent" in out["error"]["message"]


# ================================================================== streaming, logs, limits
def test_large_reads_stream_in_batches_and_sessions_are_released_even_when_the_consumer_stops_early(api, tmp_path):
    plant = tmp_path / "plant"; plant.mkdir()
    with open(plant / "big.csv", "w", newline="") as f:
        w = csv.writer(f); w.writerow(["id", "v"]); [w.writerow([i, f"v{i}"]) for i in range(1, 5001)]
    cp = tmp_path / "cp"; cp.mkdir()
    rt = api.start_agent(tmp_path, allowed_dirs=[str(plant)], allowed_hosts=[])
    conn(api, "plant_files", "csv", {"base_dir": str(plant)}, agent=rt)
    conn(api, "cp_files", "csv", {"base_dir": str(cp)})
    flow = {"chunk_size": 1000, "nodes": [{"id": "s", "type": "source", "config": {"connection": "plant_files", "object": "big.csv"}},
                                          {"id": "t", "type": "target", "config": {"connection": "cp_files", "object": "copy.csv"}}], "edges": [{"source": "s", "target": "t"}]}
    pv = api.post("/flows/preview", {"definition": flow, "environment": "DEV", "node": "s", "limit": 5, "source_rows": 100}).json()
    assert pv["rows_in_sample"] == 100 and pv["sources"]["s"]["truncated"]
    assert rt._sessions == {}  # preview stopped after 100 rows: the agent-side generator was closed
    deploy(api, "bigcopy", flow)
    res = run(api, "bigcopy")
    assert res["status"] == "SUCCEEDED" and res["targets"]["t"]["records_written"] == 5000
    rows = read_csv(cp / "copy.csv")
    assert [r["id"] for r in rows] == [str(i) for i in range(1, 5001)] and rt._sessions == {}


def test_the_agents_local_log_records_every_instruction_and_never_secrets_settings_or_data(api, internal, tmp_path):
    plant = tmp_path / "plant"; plant.mkdir()
    (plant / "pii.csv").write_text("id,ssn\n1,SECRET-ROW-VALUE-123\n")
    rt = api.start_agent(tmp_path, secrets={"crm-token": TOKEN}, allowed_dirs=[str(plant)], allowed_hosts=["127.0.0.1"])
    conn(api, "crm", "rest", {"base_url": internal.base, "auth_type": "bearer", "max_retries": "0", "test_path": "/h"}, agent=rt, refs={"token": "crm-token"})
    conn(api, "pii", "csv", {"base_dir": str(plant)}, agent=rt)
    api.post("/connections/crm/test?environment=DEV")
    api.post("/connections/pii/discover", {"environment": "DEV", "object": "pii.csv"})
    api.post("/connections/pii/discover", {"environment": "DEV", "object": "../../escape.csv"})
    time.sleep(0.5)
    text_ = open(rt.cfg["log_file"], encoding="utf-8").read()
    lines = [json.loads(x) for x in text_.splitlines() if x.strip()]
    rpcs = [x for x in lines if x["msg"] == "rpc"]
    assert {(x["op"], x["ctype"]) for x in rpcs} >= {("test_connection", "rest"), ("discover_schema", "csv")}
    assert all({"rpc", "outcome", "ms"} <= set(x) for x in rpcs) and any(x["outcome"] == "ok" for x in rpcs) and any(x["outcome"] == "error" for x in rpcs)
    assert any(x.get("dest", "").startswith("127.0.0.1:") for x in rpcs)
    for secret in (TOKEN, "SECRET-ROW-VALUE-123", "crm-token", str(plant)):
        assert secret not in text_, secret  # no credentials, no secret names, no record values, no full local paths


def test_size_limits_protect_the_agent_and_the_channel(api, tmp_path):
    plant = tmp_path / "plant"; plant.mkdir()
    with open(plant / "big.csv", "w", newline="") as f:
        w = csv.writer(f); w.writerow(["id", "v"]); [w.writerow([i, "x" * 200]) for i in range(1, 2001)]
    rt = api.start_agent(tmp_path, allowed_dirs=[str(plant)], allowed_hosts=[], max_payload_mb=0.01)  # ~10 KB
    rt.max_payload = 10_000
    conn(api, "plant_files", "csv", {"base_dir": str(plant)}, agent=rt)
    flow = {"chunk_size": 1000, "nodes": [{"id": "s", "type": "source", "config": {"connection": "plant_files", "object": "big.csv"}},
                                          {"id": "m", "type": "filter", "config": {"condition": "1 == 1"}}, {"id": "t", "type": "target", "config": {"connection": "plant_files", "object": "o.csv"}}],
            "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    pv = api.post("/flows/preview", {"definition": flow, "environment": "DEV", "node": "s"})
    assert pv.status_code == 422 and "RESPONSE_TOO_LARGE" in pv.text and "reduce the chunk size" in pv.text
    from udi.agent.gateway import get_gateway
    from udi.sdk import ConnectorError
    with api.eng.connect() as c:
        org = c.execute(text("select org_id from secure_agents")).scalar()
    with pytest.raises(ConnectorError) as e:
        get_gateway().call(rt.agent_id, org, "write", "csv", {"base_dir": str(plant)}, {}, {"records": ["x" * 1000] * 40_000}, timeout=2)
    assert e.value.code == "PAYLOAD_TOO_LARGE" and not e.value.retryable


# ================================================================== health, notifications
def test_a_silent_agent_raises_one_agent_offline_notification_per_outage(api, tmp_path):
    rx = Receiver()
    try:
        rt = api.start_agent(tmp_path)
        assert api.post("/notifications/channels", {"name": "ops", "kind": "webhook", "secrets": {"url": rx.url}, "events": ["agent.offline"], "throttle_seconds": 0}).status_code == 201
        d = Dispatcher(api.eng, api.secrets, allow_private=True, allow_http=True, base_url="https://udi.example")
        assert d.monitor_agents(datetime.utcnow()) == 0  # heartbeating: nothing to report
        rt.stop()
        time.sleep(1.5)
        late = datetime.utcnow() + timedelta(minutes=5)
        assert d.monitor_agents(late) == 1 and d.monitor_agents(late + timedelta(seconds=30)) == 0  # once, not every tick
        d.tick(late)
        body = rx.json()
        assert body["event"] == "agent.offline" and ["Agent", "plant-1"] in body["facts"] and body["severity"] == "error" and body["link"].endswith("/agents")
        with Session(api.eng) as db:  # a SECOND outage (after it came back and went quiet again) is a new notification
            a = db.get(m.SecureAgent, rt.agent_id)
            a.last_heartbeat = datetime.utcnow() - timedelta(hours=1)
            db.commit()
        assert d.monitor_agents(datetime.utcnow() + timedelta(seconds=1)) == 1
    finally:
        rx.close()


def test_agent_activity_shows_metadata_only(api, tmp_path):
    plant = tmp_path / "plant"; plant.mkdir()
    (plant / "a.csv").write_text("id,secret_col\n1,PRIVATE-DATA\n")
    rt = api.start_agent(tmp_path, allowed_dirs=[str(plant)], allowed_hosts=[])
    conn(api, "plant_files", "csv", {"base_dir": str(plant)}, agent=rt)
    api.post("/connections/plant_files/discover", {"environment": "DEV", "object": "a.csv"})
    act = api.get(f"/agents/{rt.agent_id}/activity").json()["items"]
    assert act and act[0]["op"] == "discover_schema" and act[0]["status"] == "DONE" and act[0]["connector_type"] == "csv" and act[0]["ms"] is not None
    assert set(act[0]) == {"op", "connector_type", "destination", "status", "error_code", "created_at", "ms", "bytes_out", "bytes_in"}
    assert "PRIVATE-DATA" not in json.dumps(act)

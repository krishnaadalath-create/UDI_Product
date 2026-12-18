"""Async execution: queue -> worker, pause/resume/cancel, crash recovery, graceful shutdown, overlap, health."""
import csv

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from udi.api.app import Settings, create_app
from udi.connectors.csv_connector import CsvConnector
from udi.engine.store import md as exec_md
from udi.jobs import MemoryQueue, jobs_md
from udi.platform import models as m
from udi.platform.bootstrap import bootstrap
from udi.platform.registry import CONNECTOR_TYPES
from udi.platform.security import InMemorySecrets
from udi.worker import Worker

V1 = "/api/v1"
PW = "correct-horse-battery"
HOOKS: dict = {}
PRE: dict = {}


class Gated(CsvConnector):
    """CSV sink that calls a hook after a chunk is durably written (before its checkpoint commits)."""

    def write(self, object_name, records, *, idempotency_key, options=None):
        seq = int(idempotency_key.rsplit(":", 1)[1])
        if PRE.get((object_name, seq)):
            PRE[(object_name, seq)]()
        res = super().write(object_name, records, idempotency_key=idempotency_key, options=options)
        hook = HOOKS.get((object_name, seq))
        if hook:
            hook()
        return res


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def read(d, name):
    with open(d / name, newline="") as f:
        return list(csv.DictReader(f))


@pytest.fixture
def env(tmp_path, monkeypatch):
    HOOKS.clear(); PRE.clear()
    monkeypatch.setitem(CONNECTOR_TYPES, "gated", Gated)
    url = f"sqlite:///{(tmp_path / 'udi.db').as_posix()}"
    eng = create_engine(url)
    m.Base.metadata.create_all(eng); exec_md.create_all(eng); jobs_md.create_all(eng)
    with Session(eng) as s:
        bootstrap(s, "acme", "Acme", "admin@acme.com", PW)
    clock = Clock()
    queue, secrets = MemoryQueue(clock), InMemorySecrets()
    app = create_app(Settings(database_url=url, jwt_secret="x" * 40, secrets=secrets, queue=queue,
                              login_attempts_per_minute=999, allow_private_destinations=True, allow_http_destinations=True))
    client = TestClient(app, raise_server_exceptions=False)
    dev = tmp_path / "dev"
    dev.mkdir()
    with open(dev / "emp.csv", "w", newline="") as f:
        w = csv.writer(f); w.writerow(["id", "name"]); [w.writerow([i, f"n{i}"]) for i in range(1, 7)]
    tok = client.post(f"{V1}/auth/login", json={"email": "admin@acme.com", "password": PW}).json()["access_token"]
    admin = {"Authorization": "Bearer " + tok}
    for code, typ in (("files", "csv"), ("sink", "gated")):
        client.post(f"{V1}/connections", json={"code": code, "name": code, "connector_type": typ}, headers=admin)
        client.put(f"{V1}/connections/{code}/environments/DEV", json={"settings": {"base_dir": str(dev)}}, headers=admin)

    def flow(code, targets):
        nodes = [{"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}}]
        edges = []
        for t, conn in targets:
            nodes.append({"id": t, "type": "target", "config": {"connection": conn, "object": f"{t}.csv"}})
            edges.append({"source": "s", "target": t})
        client.post(f"{V1}/flows", json={"code": code, "name": code, "definition": {"chunk_size": 2, "nodes": nodes,
                                                                                    "edges": edges}}, headers=admin)
        assert client.post(f"{V1}/flows/{code}/publish", headers=admin).status_code == 200
        assert client.post(f"{V1}/flows/{code}/versions/1/deployments", json={"environment": "DEV"},
                           headers=admin).status_code == 201

    def worker(**kw):
        return Worker(queue, eng, secrets, lease_s=kw.pop("lease_s", 30), base_url=kw.pop("base_url", "https://udi.example"), **kw)

    def run(code="flw"):
        return client.post(f"{V1}/executions", json={"flow": code, "version": 1, "environment": "DEV"}, headers=admin)

    def get(rid):
        return client.get(f"{V1}/executions/{rid}", headers=admin).json()

    def post(path):
        return client.post(f"{V1}{path}", headers=admin)

    from udi.notifications.service import Dispatcher

    def dispatcher(**kw):
        return Dispatcher(eng, secrets, allow_private=True, allow_http=True, base_url="https://udi.example", **kw)

    return type("E", (), dict(dispatcher=dispatcher, client=client, admin=admin, dev=dev, queue=queue, clock=clock, flow=flow, worker=worker,
                              run=run, get=get, post=post, eng=eng, secrets=secrets))


def test_post_returns_202_queued_and_worker_does_the_work(env):
    env.flow("flw", [("t", "sink")])
    r = env.run()
    assert r.status_code == 202 and r.json()["status"] == "QUEUED"
    rid = r.json()["id"]
    assert not (env.dev / "t.csv").exists() and env.queue.stats() == {"ready": 1, "in_flight": 0}
    w = env.worker(worker_id="w-1")
    assert w.drain() == 1
    d = env.get(rid)
    assert d["status"] == "SUCCEEDED" and d["targets"]["t"]["records_written"] == 6 and d["finished_at"]
    assert len(read(env.dev, "t.csv")) == 6
    assert env.queue.stats() == {"ready": 0, "in_flight": 0}
    h = env.client.get(f"{V1}/system/workers", headers=env.admin).json()
    assert [(x["id"], x["alive"], x["jobs_done"]) for x in h["workers"]] == [("w-1", True, 1)]


def test_overlap_prevention_and_audit(env):
    env.flow("flw", [("t", "sink")])
    rid = env.run().json()["id"]
    dup = env.run()
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "ALREADY_RUNNING"
    env.worker().drain()
    assert env.run().status_code == 202  # allowed again once finished
    acts = [e["action"] for e in env.client.get(f"{V1}/audit", headers=env.admin).json()["items"]]
    assert acts.count("execution.start") == 2 and rid


def test_pause_mid_run_then_resume_without_duplicates(env):
    env.flow("flw", [("t", "sink")])
    rid = env.run().json()["id"]
    HOOKS[("t.csv", 0)] = lambda: env.post(f"/executions/{rid}/pause")  # operator pauses during chunk 0
    env.worker().drain()
    d = env.get(rid)
    assert d["status"] == "PAUSED" and d["targets"]["t"]["status"] == "PAUSED"
    assert d["pause_requested"] is False and d["finished_at"] is None  # paused is not finished; request is served
    assert d["targets"]["t"]["records_written"] == 2 and len(read(env.dev, "t.csv")) == 2  # chunk 0 durable
    assert env.queue.stats() == {"ready": 0, "in_flight": 0}  # nothing left in the queue while paused
    assert env.post(f"/executions/{rid}/pause").status_code == 409  # already paused
    HOOKS.clear()
    assert env.post(f"/executions/{rid}/resume").json()["status"] == "QUEUED"
    env.worker().drain()
    d = env.get(rid)
    assert d["status"] == "SUCCEEDED" and d["targets"]["t"]["attempts"] == 2
    assert [r["id"] for r in read(env.dev, "t.csv")] == ["1", "2", "3", "4", "5", "6"]


def test_cancel_mid_run_preserves_finished_targets_and_retry_completes(env):
    env.flow("flw", [("a", "sink"), ("b", "sink")])  # targets run in id order: a then b
    rid = env.run().json()["id"]
    HOOKS[("b.csv", 0)] = lambda: env.post(f"/executions/{rid}/cancel")
    env.worker().drain()
    d = env.get(rid)
    assert d["status"] == "CANCELLED"
    assert d["targets"]["a"]["status"] == "SUCCEEDED" and d["targets"]["b"]["status"] == "CANCELLED"
    assert len(read(env.dev, "a.csv")) == 6 and len(read(env.dev, "b.csv")) == 2  # committed work preserved
    HOOKS.clear()
    assert env.post(f"/executions/{rid}/retry").status_code == 202  # a cancelled run can be retried
    env.worker().drain()
    d = env.get(rid)
    assert d["status"] == "SUCCEEDED" and d["targets"]["a"]["attempts"] == 1  # 'a' was not re-run
    assert [r["id"] for r in read(env.dev, "b.csv")] == ["1", "2", "3", "4", "5", "6"]


def test_cancel_and_pause_while_still_queued(env):
    env.flow("flw", [("t", "sink")])
    rid = env.run().json()["id"]
    assert env.post(f"/executions/{rid}/cancel").status_code == 202
    env.worker().drain()
    d = env.get(rid)
    assert d["status"] == "CANCELLED" and not (env.dev / "t.csv").exists()
    assert env.post(f"/executions/{rid}/cancel").status_code == 409  # already terminal
    rid2 = env.run().json()["id"]
    env.post(f"/executions/{rid2}/pause")
    env.worker().drain()
    assert env.get(rid2)["status"] == "PAUSED" and not (env.dev / "t.csv").exists()
    assert env.post(f"/executions/{rid2}/cancel").json()["status"] == "CANCELLED"  # cancel a paused run directly


def test_worker_crash_is_recovered_after_lease_expiry_without_duplicates(env):
    env.flow("flw", [("t", "sink")])
    rid = env.run().json()["id"]

    def crash():
        raise KeyboardInterrupt("simulated kill -9 of the worker process")  # BaseException: no cleanup, no ack

    HOOKS[("t.csv", 1)] = crash
    with pytest.raises(KeyboardInterrupt):
        env.worker(worker_id="dead").drain()
    assert env.queue.stats() == {"ready": 0, "in_flight": 1}  # claimed by a worker that will never ack
    assert env.worker().drain() == 0  # lease still valid: nobody steals it early
    HOOKS.clear()
    env.clock.t += 31  # lease expires
    assert env.worker(worker_id="alive").drain() == 1
    d = env.get(rid)
    assert d["status"] == "SUCCEEDED"
    assert [r["id"] for r in read(env.dev, "t.csv")] == ["1", "2", "3", "4", "5", "6"]  # chunk 1 was NOT rewritten


def test_graceful_shutdown_hands_job_back_and_another_worker_finishes(env):
    env.flow("flw", [("t", "sink")])
    rid = env.run().json()["id"]
    w1 = env.worker(worker_id="w1")
    HOOKS[("t.csv", 0)] = w1.stop  # SIGTERM arrives mid-run
    w1.drain()
    d = env.get(rid)
    assert d["status"] == "QUEUED" and d["targets"]["t"]["status"] == "PENDING" and len(read(env.dev, "t.csv")) == 2
    assert env.queue.stats() == {"ready": 1, "in_flight": 0}  # nack'ed: claimable immediately, no lease wait
    HOOKS.clear()
    env.worker(worker_id="w2").drain()
    assert env.get(rid)["status"] == "SUCCEEDED" and len(read(env.dev, "t.csv")) == 6


def test_poison_job_fails_the_run_instead_of_looping(env):
    env.flow("flw", [("t", "sink")])
    rid = env.run().json()["id"]
    PRE[("t.csv", 0)] = lambda: (_ for _ in ()).throw(KeyboardInterrupt("crash before the write"))
    for _ in range(2):  # two deliveries crash their worker
        with pytest.raises(KeyboardInterrupt):
            env.worker(max_attempts=2).drain()
        env.clock.t += 31
    PRE.clear()
    env.worker(max_attempts=2).drain()  # third delivery exceeds max_attempts
    d = env.get(rid)
    assert d["status"] == "FAILED" and "gave up" in d["error"]
    assert env.queue.stats() == {"ready": 0, "in_flight": 0}


def test_failed_target_blocks_nothing_and_retry_is_async(env):
    env.flow("flw", [("a", "sink"), ("b", "sink")])
    rid = env.run().json()["id"]
    HOOKS[("b.csv", 1)] = lambda: (_ for _ in ()).throw(RuntimeError("target outage"))
    env.worker().drain()
    d = env.get(rid)
    assert d["status"] == "PARTIAL_SUCCESS" and d["targets"]["b"]["status"] == "FAILED"
    HOOKS.clear()
    r = env.post(f"/executions/{rid}/retry")
    assert r.status_code == 202 and r.json()["status"] == "QUEUED"
    env.worker().drain()
    d = env.get(rid)
    assert d["status"] == "SUCCEEDED" and d["targets"]["a"]["attempts"] == 1
    assert len(read(env.dev, "a.csv")) == 6 and len(read(env.dev, "b.csv")) == 6
    assert env.post(f"/executions/{rid}/retry").status_code == 409  # nothing left to retry


def test_control_endpoints_enforce_permissions_and_states(env):
    env.flow("flw", [("t", "sink")])
    rid = env.run().json()["id"]
    uid = env.client.post(f"{V1}/users", json={"email": "v@acme.com", "password": PW + "!"}, headers=env.admin).json()["id"]
    env.client.post(f"{V1}/users/{uid}/roles", json={"role": "Viewer", "environment": None}, headers=env.admin)
    v = {"Authorization": "Bearer " + env.client.post(f"{V1}/auth/login", json={
        "email": "v@acme.com", "password": PW + "!"}).json()["access_token"]}
    for act in ("pause", "resume", "cancel", "retry"):
        body = {"json": {}} if act == "retry" else {}
        assert env.client.post(f"{V1}/executions/{rid}/{act}", headers=v, **body).status_code == 403, act
        assert env.client.post(f"{V1}/executions/nope/{act}", headers=env.admin,
                               **({"json": {}} if act == "retry" else {})).status_code == 404
    assert env.client.get(f"{V1}/system/workers", headers=v).status_code == 403
    assert env.post(f"/executions/{rid}/resume").status_code == 409  # not paused
    assert env.client.post(f"{V1}/executions/{rid}/retry", json={}, headers=env.admin).status_code == 409  # not finished

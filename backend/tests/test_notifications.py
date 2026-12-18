"""Notifications end to end: producers -> outbox -> dispatcher -> real local HTTP/SMTP receivers."""
import hashlib
import hmac
import json
import threading
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from net_fakes import Receiver, Smtp
from test_workers import HOOKS, PRE, V1, env, read  # noqa: F401  (env is a fixture)
from udi.api.app import Settings, create_app
from udi.notifications.service import Dispatcher, emit
from udi.platform import models as m
from udi.scheduling.service import Scheduler
from udi.sdk import ConnectorError

ALL = ["execution.started", "execution.completed", "execution.failed", "execution.partial", "connector.failure", "worker.failure",
       "schedule.failure", "agent.offline", "approval.requested", "approval.decided"]


@pytest.fixture
def rx():
    r = Receiver()
    yield r
    r.close()


def mkchan(env_, rx_=None, **over):
    body = {"name": "ops", "kind": "webhook", "secrets": {"url": rx_.url if rx_ else "http://127.0.0.1:9/x", "signing_secret": "sig-key-123"},
            "events": ALL, "throttle_seconds": 0} | over
    r = env_.client.post(f"{V1}/notifications/channels", json=body, headers=env_.admin)
    assert r.status_code == 201, r.text
    return r.json()


def rows(env_, **flt):
    with Session(env_.eng) as db:
        q = select(m.NotificationHistory)
        for k, v in flt.items():
            q = q.where(getattr(m.NotificationHistory, k) == v)
        return db.scalars(q.order_by(m.NotificationHistory.created_at)).all()


def run_flow(env_, code="flw"):
    rid = env_.client.post(f"{V1}/executions", json={"flow": code, "version": 1, "environment": "DEV"}, headers=env_.admin).json()["id"]
    env_.worker().drain()
    return rid


# ---------------------------------------------------------------- channels: CRUD, secrets, validation
def test_channel_crud_keeps_secrets_write_only_everywhere(env, rx):
    c = mkchan(env, rx, name="hook1")
    assert c["has_secret"] and c["destination"] == "127.0.0.1" and "url" not in json.dumps(c) and "sig-key-123" not in json.dumps(c)
    lst = env.client.get(f"{V1}/notifications/channels", headers=env.admin)
    audit = env.client.get(f"{V1}/audit", headers=env.admin)
    for blob in (lst.text, audit.text):
        assert "sig-key-123" not in blob and rx.url not in blob
    with env.eng.connect() as conn:  # not in any plain DB column either
        dump = json.dumps([tuple(r) for r in conn.execute(text("select * from notification_configs"))], default=str)
    assert "sig-key-123" not in dump and rx.url not in dump
    # update keeps secrets that are omitted, replaces those provided
    body = {"name": "hook1", "kind": "webhook", "events": ["execution.failed"], "secrets": {}, "throttle_seconds": 0}
    u = env.client.put(f"{V1}/notifications/channels/{c['id']}", json=body, headers=env.admin).json()
    assert u["events"] == ["execution.failed"] and u["has_secret"]
    assert env.client.post(f"{V1}/notifications/channels/{c['id']}/test", headers=env.admin).json()["ok"] is True  # url + signing key survived
    assert rx.requests and "x-udi-signature" in rx.requests[-1]["headers"]
    rotated = {**body, "secrets": {"signing_secret": "new-key-456"}}
    assert env.client.put(f"{V1}/notifications/channels/{c['id']}", json=rotated, headers=env.admin).status_code == 200
    env.client.post(f"{V1}/notifications/channels/{c['id']}/test", headers=env.admin)
    req = rx.requests[-1]
    good = "sha256=" + hmac.new(b"new-key-456", req["headers"]["x-udi-timestamp"].encode() + b"." + req["body"], hashlib.sha256).hexdigest()
    assert req["headers"]["x-udi-signature"] == good  # only the provided secret changed; the URL was kept
    assert env.client.post(f"{V1}/notifications/channels/{c['id']}/disable", headers=env.admin).json()["enabled"] is False
    assert env.client.delete(f"{V1}/notifications/channels/{c['id']}", headers=env.admin).status_code == 204
    assert env.client.get(f"{V1}/notifications/channels", headers=env.admin).json()["items"] == []


def test_channel_validation_messages(env, rx):
    flow_ok = lambda **kw: env.client.post(f"{V1}/notifications/channels", headers=env.admin, json={  # noqa: E731
        "name": kw.pop("name", "x"), "kind": "webhook", "secrets": {"url": rx.url}, "events": ["execution.failed"]} | kw)
    assert flow_ok(events=["execution.exploded"]).status_code == 422
    assert flow_ok(events=[]).status_code == 422
    assert flow_ok(kind="sms").json()["error"]["code"] == "INVALID_CHANNEL"
    assert "unknown environment" in flow_ok(environments=["NOPE"]).json()["error"]["message"]
    assert "unknown integration" in flow_ok(flows=["ghost"]).json()["error"]["message"]
    assert "unexpected secret" in flow_ok(secrets={"url": rx.url, "password": "x"}).json()["error"]["message"]
    assert "URL is required" in flow_ok(secrets={}).json()["error"]["message"]
    em = lambda **s: env.client.post(f"{V1}/notifications/channels", headers=env.admin, json={  # noqa: E731
        "name": "mail", "kind": "email", "events": ["execution.failed"], "settings": {"host": "127.0.0.1", "port": 25, "security": "none",
                                                                                    "from": "udi@acme.com", "to": ["ops@acme.com"]} | s})
    bad = em(to=["nope"])
    assert bad.status_code == 422 and "invalid email" in bad.json()["error"]["message"]
    assert em(to=[]).status_code == 422 and em(port=70000).status_code == 422 and em(security="plain").status_code == 422
    assert em(**{"from": "not-an-address"}).status_code == 422
    assert em().status_code == 201 and em().status_code == 409  # created once; the same name again conflicts
    assert flow_ok(name="dup").status_code == 201 and flow_ok(name="dup").status_code == 409


def test_production_settings_block_private_and_insecure_destinations(env, tmp_path):
    app = create_app(Settings(database_url=str(env.client.app.state.engine.url), jwt_secret="x" * 40, secrets=env.secrets))
    c = TestClient(app, raise_server_exceptions=False)
    tok = c.post(f"{V1}/auth/login", json={"email": "admin@acme.com", "password": "correct-horse-battery"}).json()["access_token"]
    h = {"Authorization": "Bearer " + tok}
    for url in ("https://127.0.0.1/x", "https://169.254.169.254/latest", "http://example.com/x", "https://u:p@example.com/x", "https://localhost/h"):
        r = c.post(f"{V1}/notifications/channels", headers=h, json={"name": "n", "kind": "teams", "secrets": {"url": url}, "events": ["execution.failed"]})
        assert r.status_code == 422 and r.json()["error"]["code"] in ("UNSAFE_DESTINATION", "INVALID_CHANNEL"), (url, r.text)
    r = c.post(f"{V1}/notifications/channels", headers=h, json={"name": "m", "kind": "email", "events": ["execution.failed"], "settings": {
        "host": "127.0.0.1", "port": 25, "from": "u@acme.com", "to": ["o@acme.com"]}})
    assert r.status_code == 422 and "private" in r.json()["error"]["message"]


def test_permissions_and_org_isolation(env, rx):
    c = mkchan(env, rx)
    for role in ("Designer", "Operator", "Viewer"):
        uid = env.client.post(f"{V1}/users", json={"email": f"{role}@acme.com", "password": "correct-horse-battery!"}, headers=env.admin).json()["id"]
        env.client.post(f"{V1}/users/{uid}/roles", json={"role": role, "environment": None}, headers=env.admin)
        h = {"Authorization": "Bearer " + env.client.post(f"{V1}/auth/login", json={"email": f"{role}@acme.com", "password": "correct-horse-battery!"}).json()["access_token"]}
        for call in (lambda: env.client.get(f"{V1}/notifications/channels", headers=h), lambda: env.client.get(f"{V1}/notifications/history", headers=h),
                     lambda: env.client.post(f"{V1}/notifications/channels/{c['id']}/test", headers=h),
                     lambda: env.client.delete(f"{V1}/notifications/channels/{c['id']}", headers=h),
                     lambda: env.client.post(f"{V1}/notifications/channels", headers=h, json={"name": "z", "kind": "webhook", "secrets": {"url": rx.url}, "events": ["execution.failed"]})):
            assert call().status_code == 403, role
    from sqlalchemy import create_engine
    with Session(env.eng) as db:
        from udi.platform.bootstrap import bootstrap
        bootstrap(db, "other", "Other", "admin@other.com", "correct-horse-battery")
    o = {"Authorization": "Bearer " + env.client.post(f"{V1}/auth/login", json={"email": "admin@other.com", "password": "correct-horse-battery"}).json()["access_token"]}
    assert env.client.get(f"{V1}/notifications/channels", headers=o).json()["items"] == []
    for call in (lambda: env.client.put(f"{V1}/notifications/channels/{c['id']}", headers=o, json={"name": "x", "kind": "webhook", "events": ["execution.failed"]}),
                 lambda: env.client.post(f"{V1}/notifications/channels/{c['id']}/test", headers=o),
                 lambda: env.client.delete(f"{V1}/notifications/channels/{c['id']}", headers=o)):
        assert call().status_code == 404


# ---------------------------------------------------------------- delivery
def test_test_send_reaches_the_receiver_signed_and_is_rate_limited(env, rx):
    c = mkchan(env, rx)
    r = env.client.post(f"{V1}/notifications/channels/{c['id']}/test", headers=env.admin)
    assert r.json() == {"ok": True, "error": ""}
    req = rx.requests[0]
    ts, sig = req["headers"]["x-udi-timestamp"], req["headers"]["x-udi-signature"]
    expect = "sha256=" + hmac.new(b"sig-key-123", ts.encode() + b"." + req["body"], hashlib.sha256).hexdigest()
    assert hmac.compare_digest(sig, expect) and req["headers"]["x-udi-event"] == "test" and req["headers"]["x-udi-delivery"] == "test"
    assert rx.json()["title"].startswith("Test notification")
    for _ in range(4):
        assert env.client.post(f"{V1}/notifications/channels/{c['id']}/test", headers=env.admin).status_code == 200
    assert env.client.post(f"{V1}/notifications/channels/{c['id']}/test", headers=env.admin).status_code == 429


def test_failed_test_send_explains_why(env, rx):
    rx.status = 404
    c = mkchan(env, rx)
    r = env.client.post(f"{V1}/notifications/channels/{c['id']}/test", headers=env.admin).json()
    assert r == {"ok": False, "error": "HTTP 404"}


def test_execution_lifecycle_events_are_delivered_with_metadata_but_never_row_data(env, rx):
    env.flow("flw", [("t", "sink")])
    mkchan(env, rx)
    rid = run_flow(env)
    assert [h.status for h in rows(env)] == ["PENDING", "PENDING"] and {h.event for h in rows(env)} == {"execution.started", "execution.completed"}
    st = env.dispatcher().tick(datetime.utcnow() + timedelta(seconds=1))
    assert st["sent"] == 2
    bodies = {json.loads(r["body"])["event"]: json.loads(r["body"]) for r in rx.requests}
    done = bodies["execution.completed"]
    assert done["severity"] == "success" and ["Status", "SUCCEEDED"] in done["facts"] and ["Environment", "DEV"] in done["facts"]
    assert done["link"] == f"https://udi.example/executions/{rid}" and ["Records written", "6"] in done["facts"]
    assert any("target t: SUCCEEDED (6 written, 0 rejected)" in d for d in done["details"])
    blob = json.dumps(list(bodies.values()))
    assert "n1" not in blob and "n6" not in blob  # row values from emp.csv never leave the system
    assert all(h.status == "SENT" and h.sent_at for h in rows(env))


def test_failure_events_partial_failed_and_connector_failure_with_redaction(env, rx):
    env.flow("flw", [("a", "sink"), ("b", "sink")])
    mkchan(env, rx)
    PRE[("b.csv", 0)] = lambda: (_ for _ in ()).throw(ConnectorError("cannot connect: password=hunter2 Authorization: Bearer abcdefghijklmnop", "CONNECT_FAILED", True))
    run_flow(env)
    evs = sorted(h.event for h in rows(env))
    assert evs == ["connector.failure", "execution.partial", "execution.started"]
    env.dispatcher().tick(datetime.utcnow() + timedelta(seconds=1))
    blob = json.dumps([json.loads(r["body"]) for r in rx.requests])
    assert "hunter2" not in blob and "abcdefghijklmnop" not in blob and "password=***" in blob
    part = next(json.loads(r["body"]) for r in rx.requests if json.loads(r["body"])["event"] == "execution.partial")
    assert part["severity"] == "warning" and any("target a: SUCCEEDED" in d for d in part["details"]) and any("target b: FAILED" in d for d in part["details"])


def test_fully_failed_run_sends_execution_failed(env, rx):
    env.flow("flw", [("t", "sink")])
    mkchan(env, rx, events=["execution.failed", "execution.completed"])
    PRE[("t.csv", 0)] = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    run_flow(env)
    assert [h.event for h in rows(env)] == ["execution.failed"]  # started not subscribed
    env.dispatcher().tick(datetime.utcnow() + timedelta(seconds=1))
    assert rx.json()["severity"] == "error" and "FAILED" in rx.json()["title"]


def test_subscription_filters_event_environment_flow_and_enabled(env, rx):
    env.flow("flw", [("t", "sink")])
    mkchan(env, rx, name="only-failed", events=["execution.failed"])
    mkchan(env, rx, name="test-env-only", environments=["TEST"])
    c4 = mkchan(env, rx, name="off")
    env.client.post(f"{V1}/notifications/channels/{c4['id']}/disable", headers=env.admin)
    run_flow(env)
    assert rows(env) == []  # none of the four channels subscribes to DEV + completed/started + enabled
    mkchan(env, rx, name="dev-flw", environments=["DEV"], flows=["flw"], events=["execution.completed"])
    run_flow(env)
    assert [h.event for h in rows(env)] == ["execution.completed"]


# ---------------------------------------------------------------- idempotency & flood control
def test_emit_is_idempotent_per_channel_and_dedupe_key(env, rx):
    mkchan(env, rx)
    org = env.client.get(f"{V1}/me", headers=env.admin).json()
    with Session(env.eng) as db:
        oid = db.scalar(select(m.User.org_id))
        kw = dict(org_id=oid, event="execution.failed", env_code="DEV", flow_code="flw", payload={"event": "x", "title": "t"}, dedupe_key="k1")
        assert emit(db, **kw) == 1 and emit(db, **kw) == 0
        assert emit(db, **{**kw, "dedupe_key": "k2"}) == 1
        db.commit()
    assert len(rows(env)) == 2 and org


def test_failure_events_are_throttled_but_recorded_and_success_events_are_not(env, rx):
    mkchan(env, rx, throttle_seconds=300)
    with Session(env.eng) as db:
        oid = db.scalar(select(m.User.org_id))
        now = datetime.utcnow()
        ev = lambda e, k, at: emit(db, org_id=oid, event=e, env_code="DEV", flow_code="flw", payload={"event": e, "title": "t"}, dedupe_key=k, now=at)  # noqa: E731
        ev("execution.failed", "f1", now); ev("execution.failed", "f2", now + timedelta(seconds=60)); ev("execution.failed", "f3", now + timedelta(seconds=301))
        ev("execution.completed", "c1", now); ev("execution.completed", "c2", now + timedelta(seconds=1))
        db.commit()
    st = {h.dedupe_key: h.status for h in rows(env)}
    assert st == {"f1": "PENDING", "f2": "SUPPRESSED", "f3": "PENDING", "c1": "PENDING", "c2": "PENDING"}
    assert "throttled" in next(h for h in rows(env) if h.dedupe_key == "f2").last_error
    env.dispatcher().tick(datetime.utcnow() + timedelta(seconds=600))
    assert len(rx.requests) == 4  # suppressed one never sent


# ---------------------------------------------------------------- retry / backoff / permanence
def seed_row(env_, status="PENDING", attempts=0):
    with Session(env_.eng) as db:
        oid = db.scalar(select(m.User.org_id))
        now = datetime.utcnow()
        emit(db, org_id=oid, event="execution.failed", env_code="DEV", flow_code="flw", dedupe_key="seed",
             payload={"event": "execution.failed", "severity": "error", "title": "T", "facts": [], "details": [], "at": "x"}, now=now)
        db.commit()
    return now


def test_transient_failures_back_off_exponentially_then_succeed(env, rx):
    mkchan(env, rx)
    t0 = seed_row(env)
    rx.status = [500, 503, 429, 200]
    d = env.dispatcher()
    assert d.tick(t0 + timedelta(seconds=1)) == {"sent": 0, "retry": 1, "abandoned": 0, "workers_flagged": 0, "agents_flagged": 0}
    h = rows(env)[0]
    assert (h.status, h.attempts, h.last_error) == ("PENDING", 1, "HTTP 500") and h.next_attempt_at == t0 + timedelta(seconds=1 + 60)
    assert d.tick(t0 + timedelta(seconds=30))["retry"] == 0 and len(rx.requests) == 1  # not due yet
    assert d.tick(t0 + timedelta(seconds=62))["retry"] == 1 and rows(env)[0].next_attempt_at == t0 + timedelta(seconds=62 + 300)
    assert d.tick(t0 + timedelta(seconds=400))["retry"] == 1 and rows(env)[0].last_error == "HTTP 429"
    assert d.tick(t0 + timedelta(hours=1))["sent"] == 1
    h = rows(env)[0]
    assert h.status == "SENT" and h.attempts == 4 and h.last_error == "" and len(rx.requests) == 4


def test_gives_up_after_max_attempts_and_manual_retry_resets(env, rx):
    c = mkchan(env, rx)
    t0 = seed_row(env)
    rx.status = 500
    d, t = env.dispatcher(), t0
    for _ in range(6):
        t += timedelta(hours=7)
        d.tick(t)
    h = rows(env)[0]
    assert h.status == "ABANDONED" and h.attempts == 6 and h.last_error == "HTTP 500" and len(rx.requests) == 6
    assert d.tick(t + timedelta(days=1))["sent"] == 0  # abandoned rows are not retried automatically
    rx.status = 200
    assert env.client.post(f"{V1}/notifications/history/{h.id}/retry", headers=env.admin).status_code == 202
    d.tick(datetime.utcnow() + timedelta(seconds=2))
    assert rows(env)[0].status == "SENT"
    assert env.client.post(f"{V1}/notifications/history/{h.id}/retry", headers=env.admin).status_code == 409  # only abandoned ones
    assert c


@pytest.mark.parametrize("code", [400, 401, 403, 404, 410])
def test_client_errors_are_permanent_and_not_retried(env, rx, code):
    mkchan(env, rx)
    t0 = seed_row(env)
    rx.status = code
    env.dispatcher().tick(t0 + timedelta(seconds=1))
    h = rows(env)[0]
    assert (h.status, h.attempts, h.last_error) == ("ABANDONED", 1, f"HTTP {code}")


def test_redirects_are_never_followed(env, rx):
    other = Receiver()
    try:
        mkchan(env, rx)
        t0 = seed_row(env)
        rx.status, rx.location = 302, other.url
        env.dispatcher().tick(t0 + timedelta(seconds=1))
        h = rows(env)[0]
        assert h.status == "ABANDONED" and "redirect not followed" in h.last_error and other.requests == []
    finally:
        other.close()


def test_unreachable_destination_is_transient(env):
    mkchan(env, None)  # port 9: nothing listens
    t0 = seed_row(env)
    env.dispatcher().tick(t0 + timedelta(seconds=1))
    h = rows(env)[0]
    assert h.status == "PENDING" and h.attempts == 1 and "network error" in h.last_error


def test_send_time_ssrf_recheck_blocks_a_destination_that_became_private(env, rx):
    mkchan(env, rx)  # saved while private destinations were allowed (dev)
    t0 = seed_row(env)
    strict = Dispatcher(env.eng, env.secrets)  # production policy at send time
    strict.tick(t0 + timedelta(seconds=1))
    h = rows(env)[0]
    assert h.status == "ABANDONED" and h.last_error.startswith("blocked:") and rx.requests == []


def test_deleted_or_disabled_channel_drops_queued_notifications(env, rx):
    c = mkchan(env, rx)
    t0 = seed_row(env)
    env.client.post(f"{V1}/notifications/channels/{c['id']}/disable", headers=env.admin)
    env.dispatcher().tick(t0 + timedelta(seconds=1))
    h = rows(env)[0]
    assert h.status == "ABANDONED" and "disabled" in h.last_error and rx.requests == []


def test_expired_sending_lease_is_recovered_and_concurrent_dispatchers_deliver_once(env, rx):
    mkchan(env, rx)
    t0 = seed_row(env)
    with Session(env.eng) as db:  # a dispatcher crashed mid-send long ago
        db.execute(update(m.NotificationHistory).values(status="SENDING", lease_until=t0 - timedelta(minutes=5), attempts=1))
        db.commit()
    res, barrier = [], threading.Barrier(5)

    def go():
        d = env.dispatcher()
        barrier.wait()
        res.append(d.tick(t0 + timedelta(seconds=1)))

    ts = [threading.Thread(target=go) for _ in range(5)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sum(r["sent"] for r in res) == 1 and len(rx.requests) == 1 and rows(env)[0].status == "SENT"


# ---------------------------------------------------------------- other producers
def test_worker_crash_raises_worker_failure_once(env, rx):
    env.flow("flw", [("t", "sink")])
    mkchan(env, rx, events=["worker.failure"])
    rid = env.client.post(f"{V1}/executions", json={"flow": "flw", "version": 1, "environment": "DEV"}, headers=env.admin).json()["id"]
    HOOKS[("t.csv", 0)] = lambda: (_ for _ in ()).throw(KeyboardInterrupt("kill -9"))
    with pytest.raises(KeyboardInterrupt):
        env.worker(worker_id="doomed").drain()
    with env.eng.begin() as c:  # a real kill -9 runs no cleanup: the worker row still says it was holding the run
        c.execute(text("update workers set current_run = :r where id = 'doomed'"), {"r": rid})
    d = env.dispatcher(worker_stale_seconds=45)
    assert d.tick()["workers_flagged"] == 0  # heartbeat is fresh
    later = datetime.utcnow() + timedelta(seconds=120)
    assert d.tick(later)["workers_flagged"] == 1 and d.tick(later + timedelta(seconds=5))["workers_flagged"] == 0  # once
    d.tick(later + timedelta(seconds=10))
    p = rx.json()
    assert p["event"] == "worker.failure" and ["Worker", "doomed"] in p["facts"] and p["link"].endswith(rid)
    assert len(rx.requests) == 1


def test_schedule_failures_notify_but_overlap_and_blackout_do_not(env, rx):
    env.flow("flw", [("t", "sink")])
    mkchan(env, rx, events=["schedule.failure"])
    mk = lambda **o: env.client.post(f"{V1}/schedules", headers=env.admin, json={"name": "s", "flow": "flw", "environment": "DEV", "kind": "interval",  # noqa: E731
                                                                            "spec": {"every": 1, "unit": "days"}} | o).json()
    due = lambda sid: datetime.fromisoformat(env.client.get(f"{V1}/schedules/{sid}", headers=env.admin).json()["next_run_at"])  # noqa: E731
    sc = Scheduler(env.eng, env.queue, env.secrets)
    # 1) blackout: normal operation, no notification
    s1 = mk(name="bo", blackouts=[{"start": "00:00", "end": "23:59"}])
    sc.tick(due(s1["id"]))
    assert rows(env) == []
    # 2) missed run: notification
    s2 = mk(name="late", misfire_grace_seconds=10)
    sc.tick(due(s2["id"]) + timedelta(hours=2))
    evs = rows(env)
    assert [h.event for h in evs] == ["schedule.failure"] and ["Outcome", "MISSED"] in evs[0].payload["facts"]
    # 3) not deployed
    nodes = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}},
                       {"id": "t", "type": "target", "config": {"connection": "sink", "object": "x.csv"}}], "edges": [{"source": "s", "target": "t"}]}
    env.client.post(f"{V1}/flows", json={"code": "nodeploy", "name": "n", "definition": nodes}, headers=env.admin)
    env.client.post(f"{V1}/flows/nodeploy/publish", headers=env.admin)
    s3 = mk(name="nd", flow="nodeploy")
    sc.tick(due(s3["id"]))
    assert sorted(dict(h.payload["facts"])["Outcome"] for h in rows(env)) == ["MISSED", "SKIPPED_NOT_DEPLOYED"]


def test_failed_connection_test_notifies_connector_failure(env, rx):
    mkchan(env, rx, events=["connector.failure"])
    env.client.post(f"{V1}/connections", json={"code": "broken", "name": "b", "connector_type": "csv"}, headers=env.admin)
    env.client.put(f"{V1}/connections/broken/environments/DEV", json={"settings": {"base_dir": "Z:/definitely/missing"}}, headers=env.admin)
    assert env.client.post(f"{V1}/connections/broken/test?environment=DEV", headers=env.admin).json()["ok"] is False
    env.client.post(f"{V1}/connections/broken/test?environment=DEV", headers=env.admin)  # same minute: deduped
    assert [h.event for h in rows(env)] == ["connector.failure"]
    env.dispatcher().tick(datetime.utcnow() + timedelta(seconds=1))
    assert "Connection test failed: broken" in rx.json()["title"]


def test_history_endpoint_filters_and_shows_why_a_delivery_failed(env, rx):
    c = mkchan(env, rx)
    t0 = seed_row(env)
    rx.status = 404
    env.dispatcher().tick(t0 + timedelta(seconds=1))
    h = env.client.get(f"{V1}/notifications/history", headers=env.admin).json()["items"]
    assert len(h) == 1 and h[0]["status"] == "ABANDONED" and h[0]["last_error"] == "HTTP 404" and h[0]["channel"] == "ops"
    assert env.client.get(f"{V1}/notifications/history?status=SENT", headers=env.admin).json()["items"] == []
    assert len(env.client.get(f"{V1}/notifications/history?channel={c['id']}&event=execution.failed", headers=env.admin).json()["items"]) == 1
    ev = env.client.get(f"{V1}/notifications/events", headers=env.admin).json()["items"]
    assert {e["event"] for e in ev} == set(ALL)  # every offered event is emitted by something (agent.offline since the Secure Agent exists)


# ---------------------------------------------------------------- email & teams
def test_email_delivery_uses_secret_password_and_sends_text_and_html(env):
    smtp = Smtp(require_auth=True)
    try:
        mail = {"name": "mail", "kind": "email", "events": ["execution.failed"], "throttle_seconds": 0, "secrets": {"password": "smtp-pw-9"},
                "settings": {"host": "127.0.0.1", "port": smtp.port, "security": "none", "username": "udi-bot", "from": "udi@acme.com",
                             "to": ["ops@acme.com", "lead@acme.com"]}}
        c = env.client.post(f"{V1}/notifications/channels", json=mail, headers=env.admin)
        assert c.status_code == 201 and "smtp-pw-9" not in c.text
        t0 = seed_row(env)
        assert env.dispatcher().tick(t0 + timedelta(seconds=1))["sent"] == 1
        assert smtp.auth == [("udi-bot", "smtp-pw-9")]
        msg = smtp.messages[0]
        assert msg["to"] == ["ops@acme.com", "lead@acme.com"] and "Subject: [UDI] T" in msg["data"]
        assert "text/plain" in msg["data"] and "text/html" in msg["data"]
    finally:
        smtp.close()


def test_email_permanent_vs_transient_smtp_failures(env):
    smtp = Smtp(refuse=("ops@acme.com",))
    down = Smtp(greeting="421 try later")
    try:
        for srv in (smtp, down):
            env.client.post(f"{V1}/notifications/channels", headers=env.admin, json={
                "name": f"m{srv.port}", "kind": "email", "events": ["execution.failed"], "throttle_seconds": 0,
                "settings": {"host": "127.0.0.1", "port": srv.port, "security": "none", "from": "udi@acme.com", "to": ["ops@acme.com"]}})
        t0 = seed_row(env)
        env.dispatcher().tick(t0 + timedelta(seconds=1))
        with Session(env.eng) as db:
            res = {db.get(m.NotificationConfig, h.config_id).name: (h.status, h.last_error) for h in db.scalars(select(m.NotificationHistory))}
        assert res[f"m{smtp.port}"][0] == "ABANDONED" and "refused" in res[f"m{smtp.port}"][1]
        assert res[f"m{down.port}"][0] == "PENDING" and "421" in res[f"m{down.port}"][1]  # transient: will be retried
    finally:
        smtp.close(); down.close()


def test_teams_channel_posts_an_adaptive_card(env, rx):
    env.client.post(f"{V1}/notifications/channels", headers=env.admin, json={"name": "teams", "kind": "teams", "secrets": {"url": rx.url},
                                                                             "events": ["execution.failed"], "throttle_seconds": 0})
    t0 = seed_row(env)
    env.dispatcher().tick(t0 + timedelta(seconds=1))
    card = rx.json()
    assert card["type"] == "message" and card["attachments"][0]["content"]["type"] == "AdaptiveCard"
    assert card["attachments"][0]["content"]["body"][0]["text"] == "T" and "x-udi-signature" not in rx.requests[0]["headers"]


def test_channel_create_and_update_work_with_the_real_encrypted_db_secrets_store(env, rx):
    """Regression: the in-memory test store hid a SQLite write-lock deadlock between the request's own session
    (after an explicit flush) and the DB-backed secrets store writing through a second connection."""
    import time
    from udi.platform.secrets_store import EncryptedDbSecrets, secrets_md
    secrets_md.create_all(env.eng)
    store = EncryptedDbSecrets(env.eng, EncryptedDbSecrets.generate_key())
    app = create_app(Settings(database_url=str(env.eng.url), jwt_secret="x" * 40, secrets=store, allow_private_destinations=True,
                              allow_http_destinations=True))
    c = TestClient(app, raise_server_exceptions=False)
    h = {"Authorization": "Bearer " + c.post(f"{V1}/auth/login", json={"email": "admin@acme.com", "password": "correct-horse-battery"}).json()["access_token"]}
    body = {"name": "dbsec", "kind": "webhook", "secrets": {"url": rx.url, "signing_secret": "k1"}, "events": ["execution.failed"], "throttle_seconds": 0}
    t = time.time()
    r = c.post(f"{V1}/notifications/channels", json=body, headers=h)
    assert r.status_code == 201 and time.time() - t < 3, (r.status_code, r.text)
    cid = r.json()["id"]
    assert c.post(f"{V1}/notifications/channels/{cid}/test", headers=h).json()["ok"] is True
    upd = {**body, "secrets": {"signing_secret": "k2"}, "name": "dbsec"}
    t = time.time()
    assert c.put(f"{V1}/notifications/channels/{cid}", json=upd, headers=h).status_code == 200 and time.time() - t < 3
    assert c.post(f"{V1}/notifications/channels/{cid}/test", headers=h).json()["ok"] is True  # URL kept, key replaced
    # a refused insert (duplicate name) leaves no orphan secret behind
    with env.eng.connect() as conn:
        before = conn.execute(text("select count(*) from secrets")).scalar()
    assert c.post(f"{V1}/notifications/channels", json=body, headers=h).status_code == 409
    with env.eng.connect() as conn:
        assert conn.execute(text("select count(*) from secrets")).scalar() == before

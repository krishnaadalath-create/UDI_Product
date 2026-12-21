"""Scheduler service with a controllable clock. Reuses the worker-test environment (queue + gated sink)."""
import threading
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from test_workers import HOOKS, PRE, V1, env, read  # noqa: F401  (env is a fixture)
from udi.platform import models as m
from udi.scheduling.service import Scheduler


def mk(env_, **over):
    body = {"name": "s1", "flow": "flw", "environment": "DEV", "kind": "interval",
            "spec": {"every": 1, "unit": "minutes"}, "timezone": "UTC"} | over
    r = env_.client.post(f"{V1}/schedules", json=body, headers=env_.admin)
    assert r.status_code == 201, r.text
    return r.json()


def sched(env_):
    return Scheduler(env_.eng, env_.queue, env_.secrets)


def row(env_, sid):
    with Session(env_.eng) as db:
        return db.get(m.Schedule, sid)


def history(env_, sid):
    return env_.client.get(f"{V1}/schedules/{sid}/history", headers=env_.admin).json()["items"]


def due_at(env_, sid):
    return row(env_, sid).next_run_at


def test_fires_when_due_not_before_and_run_completes_and_settles(env):
    env.flow("flw", [("t", "sink")])
    s = mk(env)
    due = due_at(env, s["id"])
    sc = sched(env)
    assert sc.tick(due - timedelta(seconds=1))["fired"] == 0 and history(env, s["id"]) == []
    st = sc.tick(due + timedelta(seconds=2))
    assert st["fired"] == 1
    h = history(env, s["id"])
    assert len(h) == 1 and h[0]["outcome"] == "TRIGGERED" and h[0]["run_id"] and h[0]["origin"] == "SCHEDULED"
    assert row(env, s["id"]).next_run_at == due + timedelta(minutes=1)  # drift-free: due + 1 interval, not now + 1
    assert env.get(h[0]["run_id"])["status"] == "QUEUED"
    env.worker().drain()
    assert env.get(h[0]["run_id"])["status"] == "SUCCEEDED" and len(read(env.dev, "t.csv")) == 6
    sc.tick(due + timedelta(seconds=10))
    h = history(env, s["id"])
    assert h[0]["final_status"] == "SUCCEEDED" and not row(env, s["id"]).next_run_at <= due


def test_overlap_is_skipped_and_recorded_then_resumes_firing(env):
    env.flow("flw", [("t", "sink")])
    s = mk(env)
    due, sc = due_at(env, s["id"]), sched(env)
    sc.tick(due)  # run 1 stays QUEUED (no worker yet)
    st = sc.tick(due + timedelta(minutes=1))
    assert st["skipped"] == 1 and st["fired"] == 0
    outcomes = [h["outcome"] for h in history(env, s["id"])]
    assert outcomes == ["SKIPPED_OVERLAP", "TRIGGERED"]
    env.worker().drain()
    assert sched(env).tick(due + timedelta(minutes=2))["fired"] == 1  # previous run finished: fires again
    assert env.queue.stats()["ready"] == 1  # only ONE job ever queued per run


def test_blackout_window_skips_without_starting_anything(env):
    env.flow("flw", [("t", "sink")])
    s = mk(env, kind="cron", spec={"expr": "* * * * *"}, blackouts=[{"start": "00:00", "end": "23:59"}])
    due = due_at(env, s["id"])
    st = sched(env).tick(due)
    assert st["skipped"] == 1 and history(env, s["id"])[0]["outcome"] == "SKIPPED_BLACKOUT"
    assert env.queue.stats() == {"ready": 0, "in_flight": 0}


def test_misfire_is_recorded_not_replayed_and_only_one_catch_up_never_a_burst(env):
    env.flow("flw", [("t", "sink")])
    s = mk(env, misfire_grace_seconds=60)
    due, sc = due_at(env, s["id"]), sched(env)
    late = due + timedelta(hours=3)  # scheduler was down for 3 hours = 180 missed minutes
    st = sc.tick(late)
    assert st["missed"] == 1 and st["fired"] == 0
    assert history(env, s["id"])[0]["outcome"] == "MISSED" and row(env, s["id"]).next_run_at > late
    assert env.queue.stats() == {"ready": 0, "in_flight": 0}
    # with a generous grace window: exactly ONE catch-up run, not 180
    s2 = mk(env, name="s2", misfire_grace_seconds=86400)
    d2 = due_at(env, s2["id"])
    st = sc.tick(d2 + timedelta(hours=3))
    assert st["fired"] == 1 and env.queue.stats()["ready"] == 1
    assert row(env, s2["id"]).next_run_at > d2 + timedelta(hours=3)
    assert sc.tick(d2 + timedelta(hours=3, seconds=1))["fired"] == 0


def test_concurrent_schedulers_fire_exactly_once(env):
    env.flow("flw", [("t", "sink")])
    s = mk(env)
    due = due_at(env, s["id"])
    res, barrier = [], threading.Barrier(6)

    def go():
        sc = sched(env)
        barrier.wait()
        res.append(sc.tick(due + timedelta(seconds=1)))

    ts = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sum(r["fired"] for r in res) == 1
    assert [h["outcome"] for h in history(env, s["id"])] == ["TRIGGERED"]
    assert env.queue.stats()["ready"] == 1


def test_disabled_never_fires_and_enabling_does_not_replay_the_backlog(env):
    env.flow("flw", [("t", "sink")])
    s = mk(env)
    due = due_at(env, s["id"])
    assert env.client.post(f"{V1}/schedules/{s['id']}/disable", headers=env.admin).json()["next_run_at"] is None
    assert sched(env).tick(due + timedelta(days=1))["fired"] == 0 and history(env, s["id"]) == []
    en = env.client.post(f"{V1}/schedules/{s['id']}/enable", headers=env.admin).json()
    assert en["enabled"] and en["next_run_at"] is not None
    assert sched(env).tick(datetime.fromisoformat(en["next_run_at"]) - timedelta(seconds=1))["fired"] == 0


def test_not_deployed_is_skipped_and_recorded(env):
    env.flow("flw", [("t", "sink")])
    # a second flow that is published but never deployed
    from test_workers import V1 as _v  # noqa
    nodes = {"nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}},
                       {"id": "t", "type": "target", "config": {"connection": "sink", "object": "x.csv"}}],
             "edges": [{"source": "s", "target": "t"}]}
    env.client.post(f"{V1}/flows", json={"code": "undeployed", "name": "u", "definition": nodes}, headers=env.admin)
    env.client.post(f"{V1}/flows/undeployed/publish", headers=env.admin)
    s = mk(env, flow="undeployed")
    sched(env).tick(due_at(env, s["id"]))
    h = history(env, s["id"])[0]
    assert h["outcome"] == "SKIPPED_NOT_DEPLOYED" and "not deployed" in h["detail"]


def test_pinned_version_runs_that_version_not_the_latest(env):
    env.flow("flw", [("t", "sink")])
    v2 = {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": "files", "object": "emp.csv"}},
                                     {"id": "t", "type": "target", "config": {"connection": "sink", "object": "v2.csv"}}],
          "edges": [{"source": "s", "target": "t"}]}
    env.client.put(f"{V1}/flows/flw/draft", json={"definition": v2}, headers=env.admin)
    env.client.post(f"{V1}/flows/flw/publish", headers=env.admin)
    env.client.post(f"{V1}/flows/flw/versions/2/deployments", json={"environment": "DEV"}, headers=env.admin)
    pinned, latest = mk(env, name="pinned", version=1), mk(env, name="latest")
    for s in (pinned, latest):
        sched(env).tick(due_at(env, s["id"]))
        env.worker().drain()
    pv = env.get(history(env, pinned["id"])[0]["run_id"])["version"]
    lv = env.get(history(env, latest["id"])[0]["run_id"])["version"]
    assert (pv, lv) == (1, 2)
    assert env.client.post(f"{V1}/schedules", json={"name": "bad", "flow": "flw", "environment": "DEV", "kind": "interval",
                                                    "spec": {"every": 1, "unit": "minutes"}, "version": 9}, headers=env.admin).status_code == 404


def test_one_off_calendar_schedule_disables_itself_after_its_last_date(env):
    env.flow("flw", [("t", "sink")])
    soon = (datetime.utcnow() + timedelta(hours=1)).replace(microsecond=0)
    s = mk(env, kind="calendar", spec={"dates": [soon.isoformat()]})
    assert datetime.fromisoformat(s["next_run_at"]) == soon
    assert sched(env).tick(soon)["fired"] == 1
    r = row(env, s["id"])
    assert r.next_run_at is None and r.enabled is False  # nothing left to run


def test_crash_between_claim_and_start_is_recovered(env, monkeypatch):
    env.flow("flw", [("t", "sink")])
    s = mk(env)
    due, sc = due_at(env, s["id"]), sched(env)
    real = Scheduler._attempt_start
    monkeypatch.setattr(Scheduler, "_attempt_start", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("scheduler died")))
    assert sc.tick(due)["errors"] == 1
    assert history(env, s["id"])[0]["outcome"] == "CLAIMED" and env.queue.stats()["ready"] == 0  # owed, not lost
    monkeypatch.setattr(Scheduler, "_attempt_start", real)
    assert sc.tick(due + timedelta(seconds=10))["recovered"] == 0  # too fresh: another instance may still be working
    assert sc.tick(due + timedelta(seconds=40))["recovered"] == 1
    h = history(env, s["id"])
    assert len(h) == 1 and h[0]["outcome"] == "TRIGGERED" and env.queue.stats()["ready"] == 1  # one run, not two


def test_retry_policy_waits_for_delay_retries_failed_targets_and_stops_when_it_succeeds(env):
    env.flow("flw", [("a", "sink"), ("b", "sink")])
    s = mk(env, retry={"max_retries": 2, "delay_seconds": 300}, spec={"every": 1, "unit": "days"})  # will not re-fire during the test
    due, sc = due_at(env, s["id"]), sched(env)
    PRE[("b.csv", 1)] = lambda: (_ for _ in ()).throw(RuntimeError("target outage"))  # persistent: fails BEFORE the write
    sc.tick(due)
    env.worker().drain()
    rid = history(env, s["id"])[0]["run_id"]
    assert env.get(rid)["status"] == "PARTIAL_SUCCESS"
    fin = datetime.fromisoformat(env.get(rid)["finished_at"])
    assert sc.tick(fin + timedelta(seconds=100))["retried"] == 0  # before the delay
    assert sc.tick(fin + timedelta(seconds=301))["retried"] == 1  # retry 1 queued
    env.worker().drain()  # fails again (hook still installed)
    assert env.get(rid)["targets"]["a"]["attempts"] == 1  # successful target never re-run
    fin2 = datetime.fromisoformat(env.get(rid)["finished_at"])
    PRE.clear()
    assert sc.tick(fin2 + timedelta(seconds=301))["retried"] == 1  # retry 2
    env.worker().drain()
    sc.tick(fin2 + timedelta(seconds=700))
    h = history(env, s["id"])[0]
    assert h["retries_used"] == 2 and h["final_status"] == "SUCCEEDED" and env.get(rid)["status"] == "SUCCEEDED"
    assert [r["id"] for r in read(env.dev, "b.csv")] == ["1", "2", "3", "4", "5", "6"]


def test_retry_budget_is_exhausted_then_settles_as_failed(env):
    env.flow("flw", [("t", "sink")])
    s = mk(env, retry={"max_retries": 1, "delay_seconds": 0}, spec={"every": 1, "unit": "days"})
    due, sc = due_at(env, s["id"]), sched(env)
    PRE[("t.csv", 1)] = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    sc.tick(due); env.worker().drain()
    t = due + timedelta(minutes=1)
    assert sc.tick(t)["retried"] == 1
    env.worker().drain()
    sc.tick(t + timedelta(minutes=1))
    h = history(env, s["id"])[0]
    assert h["retries_used"] == 1 and h["final_status"] == "FAILED"
    assert sc.tick(t + timedelta(minutes=2))["retried"] == 0  # budget spent: no further attempts
    assert env.queue.stats()["ready"] == 0


def test_no_retry_policy_means_failures_are_just_recorded(env):
    env.flow("flw", [("t", "sink")])
    s = mk(env, spec={"every": 1, "unit": "days"})
    due, sc = due_at(env, s["id"]), sched(env)
    PRE[("t.csv", 0)] = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    sc.tick(due); env.worker().drain()
    assert sc.tick(due + timedelta(hours=1))["retried"] == 0
    assert history(env, s["id"])[0]["final_status"] == "FAILED"


def test_housekeeping_removes_old_sessions_but_never_live_or_recent_ones(env):
    s = sched(env)
    now = datetime(2027, 1, 20, 12, 0, 0)  # far ahead of the fixture's own sign-in, which therefore counts as long expired
    with Session(env.eng) as db:
        uid = db.scalars(select(m.User.id)).first()
        before = set(db.scalars(select(m.AuthSession.id)).all())
        def add(sid, expires, **kw):
            db.add(m.AuthSession(id=sid, user_id=uid, created_at=now - timedelta(days=30), last_seen_at=now - timedelta(days=30), expires_at=expires, method="password", **kw))
        add("live", now + timedelta(hours=1))
        add("expired-long-ago", now - timedelta(days=9))
        add("expired-yesterday", now - timedelta(days=1))
        add("revoked-long-ago", now + timedelta(hours=1), revoked_at=now - timedelta(days=8), revoked_reason="logout")
        add("revoked-yesterday", now + timedelta(hours=1), revoked_at=now - timedelta(days=1), revoked_reason="logout")
        db.commit()
    assert s._purge_sessions(now) == 2 + len(before)  # the two old test rows + the fixture's own long-expired session(s)
    with Session(env.eng) as db:
        assert sorted(db.scalars(select(m.AuthSession.id)).all()) == ["expired-yesterday", "live", "revoked-yesterday"]  # recent history and live sessions stay
    assert s._purge_sessions(now + timedelta(minutes=1)) == 0  # at most every 10 minutes

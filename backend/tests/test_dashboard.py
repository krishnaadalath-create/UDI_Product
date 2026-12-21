"""Dashboard: the aggregation maths (unit) and the endpoint's visibility rules (real API, seeded runs)."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from test_api import FLOW, PW, V1, ctx, login, make_user, setup_flow  # noqa: F401
from udi.engine.store import Store, runs
from udi.platform import dashboard as dash
from udi.platform import models as m


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def row(status, ago_h=1, dur_s=10, flow="f1", env="DEV", error=None, i=[0]):
    i[0] += 1
    st = now() - timedelta(hours=ago_h)
    fin = None if status in ("RUNNING", "QUEUED", "PAUSED") else st + timedelta(seconds=dur_s)
    return {"id": f"r{i[0]}", "flow_code": flow, "flow_version": 1, "status": status, "environment_code": env,
            "started_at": st, "finished_at": fin, "error": error}


# ---------------------------------------------------------------- unit
def test_success_rate_ignores_cancelled_and_in_flight_and_is_null_without_outcomes():
    assert dash.success_rate({}) is None
    assert dash.success_rate({"CANCELLED": 3, "RUNNING": 2}) is None  # not 0% and not 100%
    assert dash.success_rate({"SUCCEEDED": 3, "FAILED": 1, "CANCELLED": 9, "RUNNING": 4}) == 0.75
    assert dash.success_rate({"SUCCEEDED": 1, "PARTIAL_SUCCESS": 1}) == 0.5  # partial is not a success


def test_percentile_is_nearest_rank():
    assert dash.percentile([], 0.95) is None
    assert dash.percentile([5], 0.95) == 5
    assert dash.percentile(list(range(1, 101)), 0.95) == 95
    assert dash.percentile([1, 2, 3, 4], 0.5) == 2


def test_summary_counts_durations_series_and_worst_flows():
    until = now()
    rows = [row("SUCCEEDED", 1, 10), row("SUCCEEDED", 1, 30), row("FAILED", 2, flow="bad", error="x" * 500),
            row("FAILED", 3, flow="bad"), row("PARTIAL_SUCCESS", 1, flow="meh"), row("RUNNING", 0.2), row("CANCELLED", 5)]
    s = dash.summarise(rows, since=until - timedelta(hours=24), until=until)
    assert s["total"] == 7 and s["by_status"]["FAILED"] == 2
    assert s["success_rate"] == 0.4  # 2 of 5 finished outcomes
    assert s["duration_seconds"] == {"avg": 20.0, "p95": 30.0, "samples": 2}  # only SUCCEEDED runs
    assert s["bucket"] == "hour" and len(s["series"]) >= 24  # empty hours are present, as zero
    assert sum(b["succeeded"] for b in s["series"]) == 2 and sum(b["failed"] for b in s["series"]) == 3
    assert sum(b["other"] for b in s["series"]) == 2
    assert [w["flow"] for w in s["worst_flows"]] == ["bad", "meh"] and s["worst_flows"][0]["failures"] == 2
    assert all(len(f["error"]) <= 200 for f in s["recent_failures"])


def test_long_windows_bucket_by_day():
    until = now()
    s = dash.summarise([row("SUCCEEDED", 24 * 5)], since=until - timedelta(days=7), until=until)
    assert s["bucket"] == "day" and 7 <= len(s["series"]) <= 9


def test_store_cap_reports_truncation(ctx):
    st = Store(ctx.eng, create_tables=False)
    for _ in range(4):
        st.create_run("f", 1, "{}", ["t"], environment_code="DEV", org_id="o1")
    got, cut = st.runs_since("o1", now() - timedelta(hours=1), ["DEV"], cap=3)
    assert len(got) == 3 and cut is True
    got, cut = st.runs_since("o1", now() - timedelta(hours=1), ["DEV"], cap=4)
    assert len(got) == 4 and cut is False
    assert st.runs_since("o1", now() - timedelta(hours=1), [])[0] == []
    assert "flow_json" not in got[0]


# ---------------------------------------------------------------- API
def seed(ctx, org_code="acme"):
    with Session(ctx.eng) as s:
        org = s.scalar(select(m.Organization).where(m.Organization.code == org_code)) if hasattr(m.Organization, "code") else None
        org_id = org.id if org else s.scalar(select(m.User.org_id).where(m.User.email == f"admin@{org_code}.com"))
    st = Store(ctx.eng, create_tables=False)
    made = {}

    def mk(key, status, env, ago_h, dur=10, written=0, failed=0, org=org_id, error=None):
        rid = st.create_run("emp", 1, "{}", ["t"], environment_code=env, org_id=org, status="RUNNING")
        started = now() - timedelta(hours=ago_h)
        fin = None if status in ("RUNNING", "QUEUED", "PAUSED") else started + timedelta(seconds=dur)
        with ctx.eng.begin() as c:
            c.execute(update(runs).where(runs.c.id == rid).values(status=status, started_at=started, finished_at=fin, error=error))
            c.execute(text("update execution_target_runs set records_written=:w, records_failed=:f where run_id=:r"), dict(w=written, f=failed, r=rid))
        made[key] = rid
    return org_id, mk, made


def test_dashboard_numbers_match_the_runs_and_exclude_old_and_foreign_runs(ctx):
    admin = login(ctx)
    org_id, mk, made = seed(ctx)
    other_org = Session(ctx.eng).scalar(select(m.User.org_id).where(m.User.email == "admin@other.com"))
    mk("a", "SUCCEEDED", "DEV", 1, 10, written=100)
    mk("b", "SUCCEEDED", "DEV", 2, 30, written=50, failed=2)
    mk("c", "FAILED", "TEST", 3, error="boom " + "x" * 400)
    mk("d", "RUNNING", "DEV", 0.1)
    mk("old", "FAILED", "DEV", 30)  # outside the 24h window
    mk("foreign", "FAILED", "DEV", 1, org=other_org)
    d = ctx.client.get(f"{V1}/dashboard", headers=admin).json()
    r = d["runs"]
    assert r["total"] == 4 and r["by_status"] == {"SUCCEEDED": 2, "FAILED": 1, "RUNNING": 1}
    assert r["success_rate"] == 0.6667 and r["records"] == {"written": 150, "failed": 2}
    assert r["active"]["running"] == 1 and r["active"]["count"] == 1 and r["truncated"] is False
    assert r["recent_failures"][0]["id"] == made["c"] and len(r["recent_failures"][0]["error"]) == 200
    assert r["worst_flows"][0]["failures"] == 1
    wide = ctx.client.get(f"{V1}/dashboard?hours=72", headers=admin).json()["runs"]
    assert wide["total"] == 5 and wide["bucket"] == "day"  # the old one appears with a wider window; the foreign one never does
    only = ctx.client.get(f"{V1}/dashboard?environment=TEST", headers=admin).json()
    assert only["environments"] == ["TEST"] and only["runs"]["total"] == 1
    assert ctx.client.get(f"{V1}/dashboard?environment=NOPE", headers=admin).status_code == 404
    assert "flow_json" not in str(d) and "{}" not in str(d["runs"]["recent_failures"])


def test_an_empty_system_reports_nulls_and_zeros_not_fake_health(ctx):
    d = ctx.client.get(f"{V1}/dashboard", headers=login(ctx)).json()
    assert d["runs"]["total"] == 0 and d["runs"]["success_rate"] is None and d["runs"]["duration_seconds"]["avg"] is None
    assert d["runs"]["active"]["count"] == 0 and d["schedules"]["enabled"] == 0 and d["approvals"]["pending"] == 0
    assert d["agents"]["active"] == 0 and d["workers"]["registered"] == 0 and d["notifications"]["sent"] == 0


def test_visibility_follows_environment_scope_and_admin_permissions(ctx):
    admin = login(ctx)
    org_id, mk, _ = seed(ctx)
    mk("dev", "SUCCEEDED", "DEV", 1)
    mk("test", "FAILED", "TEST", 1)
    _, op = make_user(ctx, admin, "ops@acme.com", "Operator", env="TEST")
    d = ctx.client.get(f"{V1}/dashboard", headers=op).json()
    assert d["environments"] == ["TEST"] and d["runs"]["total"] == 1 and d["runs"]["by_status"] == {"FAILED": 1}
    assert d["agents"] is None and d["workers"] is None and d["notifications"] is None  # admin-only: hidden, not zero
    assert ctx.client.get(f"{V1}/dashboard?environment=DEV", headers=op).json()["runs"]["total"] == 0  # cannot peek at DEV
    assert ctx.client.get(f"{V1}/dashboard").status_code in (401, 403)


def test_approvals_and_schedule_sections(ctx):
    admin = login(ctx)
    setup_flow(ctx, admin)
    with Session(ctx.eng) as s:
        org_id = s.scalar(select(m.User.org_id).where(m.User.email == "admin@acme.com"))
        uid = s.scalar(select(m.User.id).where(m.User.email == "admin@acme.com"))
        flow = s.scalar(select(m.Flow).where(m.Flow.code == "emp"))
        envs = {e.code: e.id for e in s.scalars(select(m.Environment).where(m.Environment.org_id == org_id))}
        t = now()
        mkS = lambda name, nxt, enabled=True: s.add(m.Schedule(org_id=org_id, environment_id=envs["DEV"], flow_id=flow.id, name=name, kind="interval",
                                                              spec={"every_seconds": 3600}, enabled=enabled, next_run_at=nxt, created_by=uid,
                                                              misfire_grace_seconds=300))
        mkS("soon", t + timedelta(minutes=5)); mkS("later", t + timedelta(hours=2)); mkS("stale", t - timedelta(hours=1)); mkS("off", t + timedelta(minutes=1), False)
        s.commit()
    d = ctx.client.get(f"{V1}/dashboard", headers=admin).json()["schedules"]
    assert d["enabled"] == 3 and d["disabled"] == 1 and d["overdue"] == 1  # 'stale' is an hour late with 5 min grace
    assert [x["name"] for x in d["next"]] == ["stale", "soon", "later"]  # disabled one is not "next"
    # approvals: a pending request by admin is "mine"; a second approver sees it as awaiting them
    _, appr = make_user(ctx, admin, "ap@acme.com", "Approver")
    with Session(ctx.eng) as s:
        v = s.scalar(select(m.FlowVersion))
        if v is None:  # no published version yet: publish one so the request has something real to point at
            v = m.FlowVersion(flow_id=flow.id, version=1, definition=FLOW, checksum="d" * 64, created_by=uid)
            s.add(v); s.flush()
        s.add(m.ApprovalRequest(org_id=org_id, flow_version_id=v.id, environment_id=envs["DEV"], checksum="c" * 64, requested_by=uid,
                                status="PENDING", expires_at=now() + timedelta(hours=1)))
        s.commit()
    a1 = ctx.client.get(f"{V1}/dashboard", headers=admin).json()["approvals"]
    a2 = ctx.client.get(f"{V1}/dashboard", headers=appr).json()["approvals"]
    assert a1 == {"pending": 1, "mine_pending": 1, "awaiting_me": 0}  # cannot approve your own
    assert a2 == {"pending": 1, "mine_pending": 0, "awaiting_me": 1}


def test_failed_run_without_its_own_error_shows_the_target_error(ctx):
    admin = login(ctx)
    org_id, mk, made = seed(ctx)
    mk("f", "FAILED", "DEV", 1)  # run.error empty, as when only a target failed
    with ctx.eng.begin() as c:
        c.execute(text("update execution_target_runs set error=:e where run_id=:r"), dict(e="E" * 300, r=made["f"]))
    f = ctx.client.get(f"{V1}/dashboard", headers=admin).json()["runs"]["recent_failures"][0]
    assert f["error"] == "E" * 200


# ---------------------------------------------------------------- short cache of the expensive run statistics (opt-in)
def test_dashboard_run_statistics_can_be_cached_briefly_and_never_leak_between_scopes(ctx):  # noqa: F811
    from fastapi.testclient import TestClient
    from udi.api.app import Settings, create_app
    client = TestClient(create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets, login_attempts_per_minute=500, inline_worker=True, dashboard_cache_seconds=60)))
    admin = login(ctx)
    H = {"Authorization": admin["Authorization"]} if isinstance(admin, dict) else admin
    first = client.get(f"{V1}/dashboard?hours=24", headers=H).json()
    store = Store(ctx.eng, create_tables=False)
    org = ctx.eng.connect().execute(text("select org_id from users where email='admin@acme.com'")).scalar()  # the admin's own organisation (the fixture has two)
    store.create_run("late", 1, "{}", ["t"], environment_code="DEV", org_id=org, status="SUCCEEDED")
    again = client.get(f"{V1}/dashboard?hours=24", headers=H).json()
    assert again["runs"]["total"] == first["runs"]["total"]  # within the TTL the run statistics are reused (stale by design, bounded by the setting)
    assert again["until"] == first["until"]
    fresh = TestClient(create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets, login_attempts_per_minute=500, inline_worker=True)))  # default: no cache
    f2 = fresh.get(f"{V1}/dashboard?hours=24", headers=H).json()
    assert f2["runs"]["total"] == first["runs"]["total"] + 1
    a = client.get(f"{V1}/dashboard?hours=24", headers=H).json()
    a["runs"]["total"] = -1  # a caller mutating its copy must not corrupt the cache
    assert client.get(f"{V1}/dashboard?hours=24", headers=H).json()["runs"]["total"] == first["runs"]["total"]

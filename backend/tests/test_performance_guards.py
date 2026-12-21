"""Regression guards for problems the load test (perf/, docs/PERFORMANCE.md) found: N+1 queries on list endpoints, a connection-pool deadlock under concurrency, and
database writes on read-only requests. These assert STRUCTURE (statement counts, pool separation, no timeouts), not wall-clock speed, so they are not flaky."""
import threading
from datetime import datetime, timezone

import sqlalchemy.engine as se
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from test_api import FLOW, V1, ctx, login  # noqa: F401
from udi.api.app import Settings, create_app
from udi.engine.store import Store


def app_client(ctx, **kw):  # noqa: F811
    return TestClient(create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets, login_attempts_per_minute=10_000, inline_worker=True, **kw)))


class Count:
    """Counts SQL statements (and keeps their text) issued while active."""

    def __enter__(self):
        self.stmts: list[str] = []
        self._fn = lambda conn, cur, stmt, *a: self.stmts.append(stmt)
        event.listen(se.Engine, "before_cursor_execute", self._fn)
        return self

    def __exit__(self, *a):
        event.remove(se.Engine, "before_cursor_execute", self._fn)

    def n(self, prefix: str | None = None) -> int:
        return len([s for s in self.stmts if prefix is None or s.lstrip().upper().startswith(prefix)])


def seed_flows(c, H, n):
    for i in range(n):
        assert c.post(f"{V1}/flows", json={"code": f"f{i:03d}", "name": f"F{i}", "definition": FLOW}, headers=H).status_code == 201


def test_flow_list_uses_a_constant_number_of_queries(ctx):  # noqa: F811
    c, H = app_client(ctx), login(ctx)
    seed_flows(c, H, 3)
    c.get(f"{V1}/flows", headers=H)
    with Count() as small:
        r = c.get(f"{V1}/flows", headers=H)
    seed_flows_more = [c.post(f"{V1}/flows", json={"code": f"g{i:03d}", "name": f"G{i}", "definition": FLOW}, headers=H) for i in range(25)]
    assert all(x.status_code == 201 for x in seed_flows_more)
    with Count() as big:
        r2 = c.get(f"{V1}/flows", headers=H)
    assert len(r.json()["items"]) == 3 and len(r2.json()["items"]) == 28
    assert big.n() == small.n() and big.n() <= 8, (small.n(), big.n())  # was one query per flow
    assert not any("definition" in s.split("FROM")[0] for s in big.stmts if "flow_versions" in s), "the list must not load every flow's whole definition"
    assert [i["code"] for i in r2.json()["items"]] == sorted(i["code"] for i in r2.json()["items"])  # deterministic order


def test_execution_list_uses_constant_queries_and_never_loads_flow_json(ctx):  # noqa: F811
    c, H = app_client(ctx), login(ctx)
    org = ctx.eng.connect().execute(text("select org_id from users where email='admin@acme.com'")).scalar()
    st = Store(ctx.eng, create_tables=False)
    def add(n):
        for i in range(n):
            st.create_run("f", 1, '{"big": "' + "x" * 2000 + '"}', ["t"], environment_code="DEV", org_id=org, status="SUCCEEDED")
    add(5)
    c.get(f"{V1}/executions", headers=H)
    with Count() as small:
        r1 = c.get(f"{V1}/executions", headers=H)
    add(40)
    with Count() as big:
        r2 = c.get(f"{V1}/executions?limit=50", headers=H)
    assert len(r1.json()["items"]) == 5 and len(r2.json()["items"]) == 45
    assert big.n() == small.n() and big.n() <= 10, (small.n(), big.n())  # was one permission query per run
    assert not any("flow_json" in s for s in big.stmts), "a list page must not drag every run's flow definition along"


def test_the_execution_store_has_its_own_connection_pool(ctx):  # noqa: F811
    app = create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets))
    assert app.state.store_engine is not app.state.engine and app.state.store_engine.pool is not app.state.engine.pool
    mem = create_app(Settings(database_url="sqlite://", jwt_secret="x" * 40, secrets=ctx.secrets))
    assert mem.state.store_engine is mem.state.engine  # one in-memory database = one connection: nothing to separate


def test_concurrent_requests_do_not_deadlock_a_small_connection_pool(ctx, monkeypatch):  # noqa: F811
    """With the store sharing the platform pool, N concurrent requests each held one connection and waited for a second: every one stalled until the pool timeout and
    failed with 500. A tiny pool makes that deterministic: 10 requests against a pool of 2 must all finish quickly and succeed."""
    monkeypatch.setenv("UDI_DB_POOL_SIZE", "2")
    monkeypatch.setenv("UDI_DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("UDI_DB_POOL_TIMEOUT", "5")
    c, H = app_client(ctx), login(ctx)
    org = ctx.eng.connect().execute(text("select org_id from users where email='admin@acme.com'")).scalar()
    st = Store(ctx.eng, create_tables=False)
    for _ in range(5):
        st.create_run("f", 1, "{}", ["t"], environment_code="DEV", org_id=org, status="SUCCEEDED")
    codes, errs = [], []
    def hit(path):
        try:
            codes.append(c.get(f"{V1}{path}", headers=H).status_code)
        except Exception as e:  # noqa: BLE001
            errs.append(repr(e)[:80])
    ts = [threading.Thread(target=hit, args=(p,)) for p in ["/executions", "/dashboard?hours=24"] * 6]
    t0 = datetime.now(timezone.utc); [t.start() for t in ts]; [t.join(60) for t in ts]
    assert not errs and codes.count(200) == 12, (codes, errs)
    assert (datetime.now(timezone.utc) - t0).total_seconds() < 30  # a deadlock would take the 5 s pool timeout per wave and still fail


def test_read_only_requests_do_not_write_to_the_database(ctx):  # noqa: F811
    c, H = app_client(ctx), login(ctx)
    for path in ("/dashboard?hours=24", "/approvals", "/flows", "/executions"):
        c.get(f"{V1}{path}", headers=H)  # warm: the once-a-minute session touch, lazy table creation
    for path in ("/dashboard?hours=24", "/approvals", "/flows", "/executions"):
        with Count() as w:
            assert c.get(f"{V1}{path}", headers=H).status_code == 200
        assert w.n("UPDATE") == 0 and w.n("INSERT") == 0 and w.n("DELETE") == 0, (path, [s[:80] for s in w.stmts if s.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))])


def test_pool_settings_are_read_from_the_environment(monkeypatch, tmp_path):
    from udi.db import make_engine
    monkeypatch.setenv("UDI_DB_POOL_SIZE", "7")
    monkeypatch.setenv("UDI_DB_MAX_OVERFLOW", "3")
    e = make_engine(f"sqlite:///{(tmp_path / 'x.db').as_posix()}")
    assert e.pool.size() == 7 and e.pool._max_overflow == 3

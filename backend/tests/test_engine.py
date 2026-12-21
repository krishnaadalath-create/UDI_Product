import csv
import pytest

from udi.connectors.csv_connector import CsvConnector
from udi.engine.executor import Executor, FlowInvalid
from udi.engine.expr import Expression, ExprError
from udi.engine.graph import Flow, validate_flow
from udi.engine.store import Store
from udi.sdk import Capabilities, ConnectionConfig, ConnectorError, ConnectorRegistry

FAIL: set[tuple[str, int]] = set()  # (object, chunk_seq) to fail once


class FlakyCsv(CsvConnector):
    def write(self, object_name, records, *, idempotency_key, options=None):
        seq = int(idempotency_key.rsplit(":", 1)[1])
        if (object_name, seq) in FAIL:
            raise ConnectorError("simulated outage", "OUTAGE", retryable=False)
        return super().write(object_name, records, idempotency_key=idempotency_key, options=options)


class ReadOnly(CsvConnector):
    @classmethod
    def capabilities(cls):
        return Capabilities(connector_type="ro", can_read=True)


def write_csv(d, name, rows):
    with open(d / name, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def read_csv(d, name):
    with open(d / name, newline="") as f:
        return list(csv.DictReader(f))


@pytest.fixture
def env(tmp_path):
    FAIL.clear()
    write_csv(tmp_path, "emp.csv", [
        {"emp_id": "1", "first": " Ann ", "last": "Lee", "dept_id": "10", "salary": "5000", "country": "US"},
        {"emp_id": "2", "first": "Bob", "last": "Ray", "dept_id": "20", "salary": "4000", "country": "IN"},
        {"emp_id": "3", "first": "Cy", "last": "Poe", "dept_id": "10", "salary": "", "country": "US"},
        {"emp_id": "4", "first": "Di", "last": "Fox", "dept_id": "99", "salary": "7000", "country": "UK"},
        {"emp_id": "5", "first": "Ed", "last": "Kim", "dept_id": "20", "salary": "6000", "country": "IN"},
    ])
    write_csv(tmp_path, "dept.csv", [{"dept_id": "10", "dept_name": "Eng"}, {"dept_id": "20", "dept_name": "Ops"}])
    write_csv(tmp_path, "addr.csv", [{"emp_id": "1", "city": "NYC"}, {"emp_id": "2", "city": "Pune"}])
    write_csv(tmp_path, "emp2.csv", [{"emp_id": "9", "first": "Zed", "last": "Old", "dept_id": "10",
                                     "salary": "1", "country": "US"}])
    reg = ConnectorRegistry()
    reg.register_type("csv", CsvConnector)
    reg.register_type("flaky", FlakyCsv)
    reg.register_type("ro", ReadOnly)
    cfg = {"base_dir": str(tmp_path)}
    reg.register_connection("files", ConnectionConfig(connector_type="csv", settings=cfg))
    reg.register_connection("flaky", ConnectionConfig(connector_type="flaky", settings=cfg))
    reg.register_connection("ro", ConnectionConfig(connector_type="ro", settings=cfg))
    store = Store()
    return tmp_path, reg, store, Executor(reg, store)


def src(i, obj, **kw):
    return {"id": i, "type": "source", "config": {"connection": "files", "object": obj, **kw}}


def tgt(i, obj, conn="files", **kw):
    return {"id": i, "type": "target", "config": {"connection": conn, "object": obj, **kw}}


def E(a, b, **kw):
    return {"source": a, "target": b, **kw}


# ---------------- A. topology scenarios ----------------
def test_one_to_one(env):
    d, reg, store, ex = env
    f = Flow(code="o2o", nodes=[src("s", "emp.csv"), tgt("t", "out.csv")], edges=[E("s", "t")])
    r = ex.run(f)
    assert r.status == "SUCCEEDED"
    assert len(read_csv(d, "out.csv")) == 5


def test_many_to_one_join_and_transform(env):
    d, reg, store, ex = env
    f = Flow(code="m2o", nodes=[
        src("emp", "emp.csv"), src("dept", "dept.csv"), src("addr", "addr.csv"),
        {"id": "j1", "type": "join", "config": {"type": "left", "left_keys": ["dept_id"], "right_keys": ["dept_id"]}},
        {"id": "j2", "type": "join", "config": {"type": "left", "left_keys": ["emp_id"], "right_keys": ["emp_id"]}},
        {"id": "m", "type": "map", "config": {"mappings": [
            {"target": "emp_id", "source": "emp_id"},
            {"target": "full_name", "expr": "concat(trim(first), ' ', last)"},
            {"target": "dept", "expr": "coalesce(dept_name, 'UNKNOWN')"},
            {"target": "city", "expr": "coalesce(city, 'N/A')"}]}},
        tgt("t", "consolidated.csv")],
        edges=[E("emp", "j1", target_port="left"), E("dept", "j1", target_port="right"),
               E("j1", "j2", target_port="left"), E("addr", "j2", target_port="right"),
               E("j2", "m"), E("m", "t")])
    assert ex.run(f).status == "SUCCEEDED"
    rows = {r["emp_id"]: r for r in read_csv(d, "consolidated.csv")}
    assert rows["1"]["full_name"] == "Ann Lee" and rows["1"]["dept"] == "Eng" and rows["1"]["city"] == "NYC"
    assert rows["4"]["dept"] == "UNKNOWN" and rows["4"]["city"] == "N/A"
    assert len(rows) == 5


def test_inner_right_full_join_semantics(env):
    d, reg, store, ex = env
    for jt, expected in (("inner", 3), ("right", 3), ("full", 4)):
        f = Flow(code=jt, nodes=[
            src("emp", "emp.csv", where="emp_id != '5'"), src("dept", "dept.csv"),
            {"id": "j", "type": "join", "config": {"type": jt, "left_keys": ["dept_id"], "right_keys": ["dept_id"]}},
            tgt("t", f"{jt}.csv")],
            edges=[E("emp", "j", target_port="left"), E("dept", "j", target_port="right"), E("j", "t")])
        assert ex.run(f).status == "SUCCEEDED"
        assert len(read_csv(d, f"{jt}.csv")) == expected, jt


def test_union_append(env):
    d, reg, store, ex = env
    f = Flow(code="u", nodes=[src("a", "emp.csv"), src("b", "emp2.csv"),
                              {"id": "u", "type": "union", "config": {}}, tgt("t", "u.csv")],
             edges=[E("a", "u"), E("b", "u"), E("u", "t")])
    assert ex.run(f).status == "SUCCEEDED"
    assert len(read_csv(d, "u.csv")) == 6


def test_one_to_many_independent_mappings_filters_validations(env):
    d, reg, store, ex = env
    f = Flow(code="o2m", nodes=[
        src("s", "emp.csv"),
        {"id": "hm", "type": "map", "config": {"mappings": [{"target": "id", "source": "emp_id"},
                                                            {"target": "name", "expr": "upper(last)"}]}},
        {"id": "sf", "type": "filter", "config": {"condition": "country == 'IN'"}},
        {"id": "sv", "type": "validate", "config": {"rules": [{"field": "salary", "kind": "required"}]}},
        {"id": "sm", "type": "map", "config": {"mappings": [{"target": "id", "source": "emp_id"},
                                                            {"target": "salary", "source": "salary"}]}},
        tgt("t_header", "header.csv"), tgt("t_salary", "salary.csv", key=["id"]),
        {"id": "av", "type": "validate", "config": {"rules": [{"field": "salary", "kind": "required"}]}},
        tgt("t_all", "all_salary.csv", key=["emp_id"])],
        edges=[E("s", "hm"), E("hm", "t_header"),
               E("s", "sf"), E("sf", "sm"), E("sm", "sv"), E("sv", "t_salary"),
               E("s", "av"), E("av", "t_all")])
    r = ex.run(f)
    assert r.status == "SUCCEEDED"
    assert [x["name"] for x in read_csv(d, "header.csv")] == ["LEE", "RAY", "POE", "FOX", "KIM"]
    assert {x["id"] for x in read_csv(d, "salary.csv")} == {"2", "5"}  # target-specific filter
    assert len(read_csv(d, "all_salary.csv")) == 4  # emp 3 has blank salary -> rejected here only
    errs = store.errors_for(r.run_id, "t_all")
    assert len(errs) == 1 and errs[0]["record_key"] == "3" and errs[0]["field"] == "salary"
    assert store.errors_for(r.run_id, "t_header") == []  # independent per-target validation


def test_conditional_routing_to_multiple_targets(env):
    d, reg, store, ex = env
    f = Flow(code="route", nodes=[
        src("s", "emp.csv"),
        {"id": "r", "type": "route", "config": {"routes": [{"name": "us", "condition": "country == 'US'"},
                                                           {"name": "in", "condition": "country == 'IN'"}]}},
        tgt("t_us", "us.csv"), tgt("t_in", "in.csv"), tgt("t_other", "other.csv")],
        edges=[E("s", "r"), E("r", "t_us", source_port="us"), E("r", "t_in", source_port="in"),
               E("r", "t_other", source_port="default")])
    assert ex.run(f).status == "SUCCEEDED"
    assert len(read_csv(d, "us.csv")) == 2 and len(read_csv(d, "in.csv")) == 2
    assert [x["emp_id"] for x in read_csv(d, "other.csv")] == ["4"]


def test_many_to_many_with_aggregate_and_shared_lookup(env):
    d, reg, store, ex = env
    f = Flow(code="m2m", nodes=[
        src("emp", "emp.csv"), src("emp2", "emp2.csv"), src("dept", "dept.csv"),
        {"id": "u", "type": "union", "config": {}},
        {"id": "lk", "type": "lookup", "config": {"keys": ["dept_id"], "ref_keys": ["dept_id"],
                                                  "fields": [{"ref": "dept_name", "as": "dept"}]}},
        {"id": "agg", "type": "aggregate", "config": {"group_by": ["dept"], "aggregations": [
            {"target": "headcount", "func": "count"}, {"target": "payroll", "func": "sum", "field": "salary"}]}},
        tgt("t_detail", "detail.csv"), tgt("t_summary", "summary.csv")],
        edges=[E("emp", "u"), E("emp2", "u"), E("u", "lk", target_port="main"), E("dept", "lk", target_port="ref"),
               E("lk", "t_detail"), E("lk", "agg"), E("agg", "t_summary")])
    assert ex.run(f).status == "SUCCEEDED"
    summ = {r["dept"]: r for r in read_csv(d, "summary.csv")}
    assert summ["Eng"]["headcount"] == "3" and float(summ["Eng"]["payroll"]) == 5001.0
    assert len(read_csv(d, "detail.csv")) == 6


def test_dedupe(env):
    d, reg, store, ex = env
    f = Flow(code="dd", nodes=[src("s", "emp.csv"), {"id": "d", "type": "dedupe", "config": {"keys": ["country"]}},
                               tgt("t", "dd.csv")], edges=[E("s", "d"), E("d", "t")])
    ex.run(f)
    assert len(read_csv(d, "dd.csv")) == 3


# ---------------- B. failure isolation, retry, resume ----------------
def _three_target_flow():
    return Flow(code="part", chunk_size=2, nodes=[
        src("s", "emp.csv"), tgt("t1", "p1.csv"), tgt("t2", "p2.csv", conn="flaky"), tgt("t3", "p3.csv")],
        edges=[E("s", "t1"), E("s", "t2"), E("s", "t3")])


def test_partial_failure_then_retry_only_failed_target_without_duplicates(env):
    d, reg, store, ex = env
    FAIL.add(("p2.csv", 1))  # t2 dies on its second chunk
    r = ex.run(_three_target_flow())
    assert r.status == "PARTIAL_SUCCESS"
    st = store.target_status(r.run_id)
    assert (st["t1"]["status"], st["t2"]["status"], st["t3"]["status"]) == ("SUCCEEDED", "FAILED", "SUCCEEDED")
    assert "simulated outage" in st["t2"]["error"]
    assert len(read_csv(d, "p2.csv")) == 2  # first chunk committed, preserved
    before = (d / "p1.csv").read_bytes()
    FAIL.clear()
    r2 = ex.resume(r.run_id, only_targets=["t2"])
    assert r2.status == "SUCCEEDED"
    assert (d / "p1.csv").read_bytes() == before  # successful target untouched
    ids = [x["emp_id"] for x in read_csv(d, "p2.csv")]
    assert ids == ["1", "2", "3", "4", "5"]  # resumed from checkpoint, no duplicates
    assert store.target_status(r.run_id)["t2"]["attempts"] == 2


def test_fail_fast_skips_later_targets(env):
    d, reg, store, ex = env
    FAIL.add(("p2.csv", 0))
    f = _three_target_flow()
    f.fail_fast = True
    r = ex.run(f)
    assert {k: v["status"] for k, v in r.targets.items()} == {"t1": "SUCCEEDED", "t2": "FAILED", "t3": "SKIPPED"}


def test_write_confirmed_but_checkpoint_lost_does_not_duplicate(env, monkeypatch):
    d, reg, store, ex = env
    f = Flow(code="rec", chunk_size=2, nodes=[src("s", "emp.csv"), tgt("t", "rec.csv")], edges=[E("s", "t")])
    real, calls = store.commit_chunk, {"n": 0}

    def flaky_commit(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("db down after target write")
        return real(*a, **k)

    monkeypatch.setattr(store, "commit_chunk", flaky_commit)
    r = ex.run(f)
    assert r.status == "FAILED"
    assert len(read_csv(d, "rec.csv")) == 4  # chunk 1 data landed, its checkpoint did not
    assert store.last_checkpoint(r.run_id, "t") == 0
    r2 = ex.resume(r.run_id)
    assert r2.status == "SUCCEEDED"
    assert [x["emp_id"] for x in read_csv(d, "rec.csv")] == ["1", "2", "3", "4", "5"]


def test_crash_mid_write_is_rolled_back_on_reconcile(env):
    d, reg, store, ex = env
    c = CsvConnector(ConnectionConfig(connector_type="csv", settings={"base_dir": str(d)}))
    c.write("x.csv", [{"a": "1"}], idempotency_key="k0")
    size = (d / "x.csv").stat().st_size
    with (d / "x.csv.ledger").open("a") as f:
        f.write(f"BEGIN\tk1\t{size}\n")
    with (d / "x.csv").open("a") as f:
        f.write("2\n")  # partial data from a crashed write
    assert c.reconcile("x.csv", "k1") is False
    assert (d / "x.csv").stat().st_size == size
    assert c.reconcile("x.csv", "k0") is True


def test_stop_action_fails_target_only(env):
    d, reg, store, ex = env
    f = Flow(code="stop", nodes=[
        src("s", "emp.csv"),
        {"id": "v", "type": "validate", "config": {"rules": [
            {"field": "salary", "kind": "required", "action": "stop"}]}},
        tgt("t_bad", "bad.csv"), tgt("t_ok", "ok.csv")],
        edges=[E("s", "v"), E("v", "t_bad"), E("s", "t_ok")])
    r = ex.run(f)
    assert r.status == "PARTIAL_SUCCESS" and r.targets["t_bad"]["status"] == "FAILED"


def test_warning_severity_passes_record_through(env):
    d, reg, store, ex = env
    f = Flow(code="warn", nodes=[
        src("s", "emp.csv"),
        {"id": "v", "type": "validate", "config": {"rules": [
            {"field": "salary", "kind": "required", "severity": "warning", "action": "warn"}]}},
        tgt("t", "w.csv")], edges=[E("s", "v"), E("v", "t")])
    r = ex.run(f)
    assert len(read_csv(d, "w.csv")) == 5
    assert store.errors_for(r.run_id)[0]["severity"] == "warning"
    assert r.targets["t"]["records_failed"] == 0


# ---------------- C. graph validation ----------------
def test_graph_validation_rejects_bad_structures(env):
    d, reg, store, ex = env
    cyc = Flow(code="c", nodes=[src("s", "emp.csv"), {"id": "a", "type": "filter", "config": {"condition": "1"}},
                                {"id": "b", "type": "filter", "config": {"condition": "1"}}, tgt("t", "o.csv")],
               edges=[E("s", "a"), E("a", "b"), E("b", "a"), E("b", "t")])
    assert validate_flow(cyc) == ["graph contains a cycle"]
    nojoin = Flow(code="j", nodes=[src("a", "emp.csv"), src("b", "dept.csv"),
                                   {"id": "j", "type": "join", "config": {"left_keys": ["x"], "right_keys": ["x"]}},
                                   tgt("t", "o.csv")],
                  edges=[E("a", "j", target_port="left"), E("b", "j"), E("j", "t")])
    assert any("ports" in p for p in validate_flow(nojoin))
    ro_target = Flow(code="r", nodes=[src("s", "emp.csv"), tgt("t", "o.csv", conn="ro")], edges=[E("s", "t")])
    assert any("cannot write" in p for p in validate_flow(ro_target, reg))
    badexpr = Flow(code="e", nodes=[src("s", "emp.csv"), {"id": "f", "type": "filter",
                                                        "config": {"condition": "__import__('os')"}},
                                    tgt("t", "o.csv")], edges=[E("s", "f"), E("f", "t")])
    assert any("allowlisted" in p or "disallowed" in p for p in validate_flow(badexpr))
    with pytest.raises(FlowInvalid):
        ex.run(ro_target)


def test_dead_end_and_orphan_detected(env):
    f = Flow(code="d", nodes=[src("s", "emp.csv"), {"id": "f", "type": "filter", "config": {"condition": "1"}},
                              tgt("t", "o.csv"), src("orphan", "dept.csv")], edges=[E("s", "f"), E("s", "t")])
    probs = validate_flow(f)
    assert any("dead end" in p for p in probs) and any("feeds nothing" in p for p in probs)


# ---------------- D. expression safety / connector safety ----------------
@pytest.mark.parametrize("bad", ["__import__('os').system('x')", "open('f')", "a.b.c", "[x for x in y]",
                                 "lambda: 1", "x[0]", "f(a=1)", "(1).__class__"])
def test_expression_rejects_unsafe(bad):
    with pytest.raises(ExprError):
        Expression(bad)


def test_expression_semantics():
    r = {"a": "5", "b": 2, "d": "2024-03-01", "n": None}
    assert Expression("int(a) * b + 1")(r) == 11
    assert Expression("'big' if int(a) > 3 and b == 2 else 'small'")(r) == "big"
    assert Expression("coalesce(n, 'x')")(r) == "x"
    assert Expression("format_date(to_date(d), '%d/%m/%Y')")(r) == "01/03/2024"
    with pytest.raises(ExprError):
        Expression("zzz + 1")(r)
    with pytest.raises(ExprError):
        Expression("n + 1")(r)


def test_csv_path_traversal_blocked(env):
    d, reg, store, ex = env
    c = reg.open("files")
    with pytest.raises(ConnectorError):
        list(c.read("../secret.csv", batch_size=10))


def test_schema_discovery_and_duplicate_header(env):
    d, reg, store, ex = env
    c = reg.open("files")
    s = c.discover_schema("emp.csv")
    assert {f.name: f.type for f in s.fields}["emp_id"] == "integer"
    (d / "dup.csv").write_text("a,a\n1,2\n")
    with pytest.raises(ConnectorError):
        c.discover_schema("dup.csv")


def test_invalid_expr_record_goes_to_error_records_not_silent(env):
    d, reg, store, ex = env
    f = Flow(code="m", nodes=[src("s", "emp.csv"),
                              {"id": "m", "type": "map", "config": {"mappings": [
                                  {"target": "sal", "expr": "int(salary) + 1"}]}},
                              tgt("t", "m.csv", key=["sal"])], edges=[E("s", "m"), E("m", "t")])
    r = ex.run(f)
    assert len(read_csv(d, "m.csv")) == 4
    errs = store.errors_for(r.run_id, "t")
    assert len(errs) == 1 and errs[0]["code"] == "MAP_EVAL"
    assert r.targets["t"]["records_failed"] == 1


def test_second_run_overwrites_instead_of_appending(env):
    d, reg, store, ex = env
    f = Flow(code="rr", chunk_size=2, nodes=[src("s", "emp.csv"), tgt("t", "rr.csv")], edges=[E("s", "t")])
    assert ex.run(f).status == "SUCCEEDED"
    assert ex.run(f).status == "SUCCEEDED"
    assert [x["emp_id"] for x in read_csv(d, "rr.csv")] == ["1", "2", "3", "4", "5"]  # not 10 rows


def test_append_mode_accumulates_across_runs(env):
    d, reg, store, ex = env
    f = Flow(code="ap", chunk_size=2, nodes=[src("s", "emp.csv"), tgt("t", "ap.csv", write_mode="append")],
             edges=[E("s", "t")])
    ex.run(f); ex.run(f)
    assert len(read_csv(d, "ap.csv")) == 10


def test_target_node_options_reach_the_connector(env):
    """Regression: the executor used to drop a target node's `options`, so e.g. SFTP/REST write options were silently ignored."""
    d, reg, store, ex = env
    seen = []

    class Spy(CsvConnector):
        def write(self, object_name, records, *, idempotency_key, options=None):
            seen.append(dict(options or {}))
            return super().write(object_name, records, idempotency_key=idempotency_key, options=options)

        def finalize_write(self, object_name, *, options=None):
            seen.append({"finalize": dict(options or {})})
    reg.register_type("spy", Spy)
    reg.register_connection("spy", ConnectionConfig(connector_type="spy", settings={"base_dir": str(d)}))
    f = Flow(code="opt", chunk_size=2, nodes=[src("s", "emp.csv"), tgt("t", "o.csv", conn="spy", options={"custom": "yes", "idempotency_header": "K"})], edges=[E("s", "t")])
    assert ex.run(f).status == "SUCCEEDED"
    w = [x for x in seen if "finalize" not in x]
    assert all(x["custom"] == "yes" and x["idempotency_header"] == "K" and x["chunk_size"] == 2 and x["run_id"] and x["target_id"] == "t" for x in w) and len(w) == 3
    assert seen[-1]["finalize"]["custom"] == "yes"


def test_text_functions_and_static_value_map():
    r = {"first": " ann ", "last": "lee", "code": "7", "cc": "DE", "n": None, "First Name": "Zed"}
    E = lambda t: Expression(t)(r)  # noqa: E731
    assert E("concat(trim(first), ' ', upper(last))") == "ann LEE"
    assert E("left(last, 2)") == "le" and E("right(last, 2)") == "ee" and E("right(last, 0)") == ""
    assert E("lpad(code, 3, '0')") == "007" and E("rpad(code, 3, '-')") == "7--"
    assert E("proper('mary jane')") == "Mary Jane"
    assert E("contains(last, 'e')") is True and E("startswith(last, 'l')") is True and E("endswith(last, 'x')") is False
    assert E("substr(last, 1, 2)") == "ee"
    assert len(E("today()")) == 10
    table = '[["US", "United States"], ["DE", "Germany"]]'
    assert E(f"map_value(cc, {table}, 'Other')") == "Germany"
    assert E(f"map_value('FR', {table}, 'Other')") == "Other"
    assert E(f"map_value(n, {table}, 'none')") == "none"
    assert E(f"map_value(' US ', {table}, None)") == "United States"
    assert E('col("First Name")') == "Zed"
    assert Expression('concat(col("First Name"), last)').fields() == {"First Name", "last"}
    with pytest.raises(ExprError):
        E('col("nope")')
    with pytest.raises(ExprError):
        Expression("col(first)")(r)

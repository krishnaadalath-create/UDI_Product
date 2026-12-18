import csv
import time

import pytest

from udi.connectors.csv_connector import CsvConnector
from udi.engine.graph import Flow
from udi.engine.preview import PreviewInvalid, preview_node
from udi.platform.registry import CONNECTOR_TYPES  # noqa: F401  (ensures registry module imports)
from udi.sdk import ConnectionConfig, ConnectorRegistry, RecordBatch


class SlowCsv(CsvConnector):
    def read(self, object_name, *, batch_size, cursor=None, options=None):
        for b in super().read(object_name, batch_size=batch_size, cursor=cursor, options=options):
            time.sleep(0.15)
            yield b


def wcsv(d, name, rows):
    with open(d / name, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader(); w.writerows(rows)


@pytest.fixture
def env(tmp_path):
    wcsv(tmp_path, "emp.csv", [{"emp_id": str(i), "name": f"n{i}", "dept_id": str(10 if i % 2 else 20),
                                "salary": "" if i == 3 else str(1000 * i), "hired": "2024-03-0%d" % (i % 9 + 1)}
                               for i in range(1, 21)])
    wcsv(tmp_path, "dept.csv", [{"dept_id": "10", "dept_name": "Eng"}, {"dept_id": "20", "dept_name": "Ops"}])
    reg = ConnectorRegistry()
    reg.register_type("csv", CsvConnector); reg.register_type("slow", SlowCsv)
    cfg = {"base_dir": str(tmp_path)}
    reg.register_connection("files", ConnectionConfig(connector_type="csv", settings=cfg))
    reg.register_connection("slow", ConnectionConfig(connector_type="slow", settings=cfg))
    return tmp_path, reg


def src(i, obj, conn="files", **kw):
    return {"id": i, "type": "source", "config": {"connection": conn, "object": obj, **kw}}


def E(a, b, **kw):
    return {"source": a, "target": b, **kw}


def test_preview_source_rows_columns_and_truncation(env):
    d, reg = env
    f = Flow(code="p", nodes=[src("s", "emp.csv")], edges=[])
    r = preview_node(f, reg, "s", limit=5, source_rows=12)
    assert r.columns == ["emp_id", "name", "dept_id", "salary", "hired"]
    assert [x["emp_id"] for x in r.rows] == ["1", "2", "3", "4", "5"] and r.more_rows
    assert r.rows_in_sample == 12 and r.sources["s"] == {"rows_read": 12, "truncated": True, "role": "main", "cap": 12}
    assert any("Sampled" in w for w in r.warnings)
    full = preview_node(f, reg, "s", limit=200, source_rows=100)
    assert full.rows_returned == 20 and not full.more_rows and not full.sources["s"]["truncated"] and not full.warnings


def test_partial_flow_without_target_and_intermediate_node(env):
    d, reg = env
    f = Flow(code="p", nodes=[src("s", "emp.csv"),
                              {"id": "m", "type": "map", "config": {"mappings": [
                                  {"target": "id", "source": "emp_id"},
                                  {"target": "upper_name", "expr": "upper(name)"},
                                  {"target": "hired_on", "expr": "to_date(hired)"}]}},
                              {"id": "f", "type": "filter", "config": {"condition": "int(id) > 18"}}],
             edges=[E("s", "m"), E("m", "f")])
    mid = preview_node(f, reg, "m", limit=3)
    assert mid.columns == ["id", "upper_name", "hired_on"] and mid.rows[0] == {"id": "1", "upper_name": "N1", "hired_on": "2024-03-02"}
    out = preview_node(f, reg, "f")
    assert [r["id"] for r in out.rows] == ["19", "20"]  # dates were converted to JSON-safe strings


def test_mapping_errors_are_reported_not_hidden(env):
    d, reg = env
    f = Flow(code="p", nodes=[src("s", "emp.csv"),
                              {"id": "m", "type": "map", "config": {"mappings": [
                                  {"target": "id", "source": "emp_id"}, {"target": "bonus", "expr": "int(salary) * 2"}]}},
                              {"id": "t", "type": "target", "config": {"connection": "files", "object": "o.csv", "key": ["id"]}}],
             edges=[E("s", "m"), E("m", "t")])
    r = preview_node(f, reg, "t")
    assert r.rows_in_sample == 19 and r.rejected == 1 and r.errors_total == 1
    e = r.errors[0]
    assert (e["node_id"], e["record_key"], e["code"]) == ("m", "3", "MAP_EVAL") and e["payload"]["salary"] == ""
    assert "3" not in [x["id"] for x in r.rows]


def test_lookup_and_join_use_full_reference_side_even_when_main_is_sampled(env):
    d, reg = env
    wcsv(d, "dept_big.csv", [{"dept_id": str(i), "dept_name": f"D{i}"} for i in range(1, 3000)])
    f = Flow(code="p", nodes=[src("e", "emp.csv"), src("d", "dept_big.csv"),
                              {"id": "j", "type": "join", "config": {"type": "inner", "left_keys": ["emp_id"], "right_keys": ["dept_id"]}}],
             edges=[E("e", "j", target_port="left"), E("d", "j", target_port="right")])
    r = preview_node(f, reg, "j", source_rows=5, limit=50)
    assert r.sources["e"]["role"] == "main" and r.sources["e"]["truncated"]
    assert r.sources["d"]["role"] == "reference" and not r.sources["d"]["truncated"] and r.sources["d"]["rows_read"] == 2999
    assert r.rows_in_sample == 5  # every sampled left row found its match because the reference was read fully
    assert any("matches are computed against the full reference side" in w for w in r.warnings)
    # when the reference itself overflows its cap, the user is told matches may be misleading
    r2 = preview_node(f, reg, "j", source_rows=5, reference_rows=100)
    assert r2.sources["d"]["truncated"] and any("unmatched rows may be caused by sampling" in w for w in r2.warnings)


def test_each_target_previews_independently_with_its_own_columns_and_validation(env):
    d, reg = env
    f = Flow(code="p", nodes=[
        src("s", "emp.csv"),
        {"id": "hdr", "type": "map", "config": {"mappings": [{"target": "id", "source": "emp_id"}, {"target": "n", "source": "name"}]}},
        {"id": "sal_v", "type": "validate", "config": {"rules": [{"field": "salary", "kind": "required"}]}},
        {"id": "t_hdr", "type": "target", "config": {"connection": "files", "object": "h.csv", "columns": ["n", "id"]}},
        {"id": "t_sal", "type": "target", "config": {"connection": "files", "object": "s.csv", "key": ["emp_id"]}}],
        edges=[E("s", "hdr"), E("hdr", "t_hdr"), E("s", "sal_v"), E("sal_v", "t_sal")])
    h, s = preview_node(f, reg, "t_hdr", limit=2), preview_node(f, reg, "t_sal", limit=2)
    assert h.columns == ["n", "id"] and h.projected_to_target_columns and h.rows[0] == {"n": "n1", "id": "1"}
    assert h.rejected == 0
    assert s.columns[:2] == ["emp_id", "name"] and s.rejected == 1 and s.errors[0]["record_key"] == "3"


def test_route_ports_preview(env):
    d, reg = env
    f = Flow(code="p", nodes=[src("s", "emp.csv"),
                              {"id": "r", "type": "route", "config": {"routes": [{"name": "eng", "condition": "dept_id == '10'"}]}},
                              {"id": "t1", "type": "target", "config": {"connection": "files", "object": "a.csv"}},
                              {"id": "t2", "type": "target", "config": {"connection": "files", "object": "b.csv"}}],
             edges=[E("s", "r"), E("r", "t1", source_port="eng"), E("r", "t2", source_port="default")])
    assert preview_node(f, reg, "t1").rows_in_sample == 10 and preview_node(f, reg, "t2").rows_in_sample == 10


def test_aggregate_and_dedupe_over_sample(env):
    d, reg = env
    f = Flow(code="p", nodes=[src("s", "emp.csv"), {"id": "a", "type": "aggregate", "config": {
        "group_by": ["dept_id"], "aggregations": [{"target": "n", "func": "count"}, {"target": "tot", "func": "sum", "field": "salary"}]}}],
             edges=[E("s", "a")])
    r = preview_node(f, reg, "a", source_rows=6)
    assert {x["dept_id"]: x["n"] for x in r.rows} == {"10": 3, "20": 3} and any("sample only" in w for w in r.warnings)


def test_invalid_upstream_graph_gives_actionable_problems(env):
    d, reg = env
    bad = Flow(code="p", nodes=[src("s", "emp.csv"), {"id": "j", "type": "join", "config": {"left_keys": ["a"], "right_keys": ["a"]}}],
               edges=[E("s", "j", target_port="left")])
    with pytest.raises(PreviewInvalid) as e:
        preview_node(bad, reg, "j")
    assert any("ports" in p for p in e.value.problems)
    with pytest.raises(PreviewInvalid):
        preview_node(bad, reg, "nope")
    cyc = Flow(code="p", nodes=[src("s", "missing.csv")], edges=[])
    with pytest.raises(PreviewInvalid) as e2:
        preview_node(cyc, reg, "s")
    assert "NOT_FOUND" in str(e2.value) and "missing.csv" in str(e2.value)
    badexpr = Flow(code="p", nodes=[src("s", "emp.csv"), {"id": "f", "type": "filter", "config": {"condition": "__import__('os')"}}],
                   edges=[E("s", "f")])
    with pytest.raises(PreviewInvalid):
        preview_node(badexpr, reg, "f")


def test_preview_never_writes_anything(env):
    d, reg = env
    before = sorted(p.name for p in d.iterdir())
    f = Flow(code="p", nodes=[src("s", "emp.csv"), {"id": "t", "type": "target", "config": {"connection": "files", "object": "out.csv"}}],
             edges=[E("s", "t")])
    preview_node(f, reg, "t")
    assert sorted(p.name for p in d.iterdir()) == before  # no out.csv, no ledger


def test_time_limit_returns_partial_result(env):
    d, reg = env
    wcsv(d, "many.csv", [{"id": str(i)} for i in range(1000)])  # 5 batches of 200 x 0.15 s > 0.4 s limit
    f = Flow(code="p", nodes=[src("s", "many.csv", conn="slow")], edges=[])
    r = preview_node(f, reg, "s", source_rows=1000, timeout_s=0.4)
    assert r.timed_out and any("time limit" in w for w in r.warnings)


def test_limits_are_clamped(env):
    d, reg = env
    f = Flow(code="p", nodes=[src("s", "emp.csv")], edges=[])
    assert preview_node(f, reg, "s", limit=10_000).rows_returned == 20
    assert preview_node(f, reg, "s", limit=0).rows_returned == 1


def test_target_preview_shows_only_the_columns_the_sink_would_write(env):
    d, reg = env
    f = Flow(code="p", nodes=[src("s", "emp.csv"),
                              {"id": "m", "type": "map", "config": {"mappings": [
                                  {"target": "id", "source": "emp_id"}, {"target": "n", "source": "name"},
                                  {"target": "extra", "const": "x"}]}},
                              {"id": "t", "type": "target", "config": {"connection": "files", "object": "o.csv", "columns": ["n", "id", "absent"]}}],
             edges=[E("s", "m"), E("m", "t")])
    r = preview_node(f, reg, "t", limit=1)
    assert r.columns == ["n", "id", "absent"] and r.rows == [{"n": "n1", "id": "1", "absent": None}]  # no 'extra'
    # the intermediate node still shows everything it produces
    assert "extra" in preview_node(f, reg, "m", limit=1).columns

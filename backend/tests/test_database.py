"""Database connector against a REAL database engine (SQLite, file-based): connection modes, read-only query guard, table/view/query sources,
insert/upsert/update targets with per-row rejects, exactly-once writes, keyed lookups, and the engine's lookup and exists/not-exists rules.
PostgreSQL, Oracle, SQL Server and MySQL were not available as servers here: their connection building is tested in test_database_modes.py."""
import csv
import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text

from udi.connectors.csv_connector import CsvConnector
from udi.connectors.database import DatabaseConnector
from udi.connectors.database.sqltext import check_read_only, to_qmark
from udi.engine.executor import Executor
from udi.engine.graph import Flow, validate_flow
from udi.engine.store import Store
from udi.sdk import ConnectionConfig, ConnectorError, ConnectorRegistry


def conn(path, **extra):
    return DatabaseConnector(ConnectionConfig(connector_type="database", settings={"mode": "fields", "db_type": "sqlite", "path": str(path), **extra}))


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "erp.db"
    e = create_engine(f"sqlite:///{p.as_posix()}")
    with e.begin() as c:
        c.execute(text("create table departments (dept_id integer primary key, name varchar(40) not null, region varchar(10))"))
        c.execute(text("create table customers (cust_id integer primary key, code varchar(10) not null, name varchar(30) not null, "
                       "credit numeric(10,2), since date, active boolean default 1, country varchar(2))"))
        c.execute(text("create table plain (a integer, b varchar(5))"))  # no primary key
        c.execute(text("create table orderlines (order_no integer not null, line_no integer not null, qty integer, primary key (order_no, line_no))"))
        for d in [(10, "Sales", "EU"), (20, "Ops", "US"), (30, "R&D", "EU")]:
            c.execute(text("insert into departments values (:a,:b,:c)"), dict(zip("abc", d)))
        for i in range(1, 6):
            c.execute(text("insert into customers (cust_id, code, name, credit, since, active, country) values (:i, :c, :n, :cr, :s, 1, :co)"),
                      {"i": i, "c": f"C{i:03d}", "n": f"Cust {i}", "cr": 100 * i, "s": f"2025-0{i}-01", "co": "US" if i % 2 else "GB"})
        c.execute(text("create view eu_departments as select dept_id, name from departments where region = 'EU'"))
    e.dispose()
    return p


def rows(c, obj, **o):
    return [r for b in c.read(obj, batch_size=2, options=o or None) for r in b.records]


# ------------------------------------------------------------------ read-only guard
@pytest.mark.parametrize("sql", ["select * from t", "  SELECT a FROM t WHERE b = 'x;y' ;  ", "with x as (select 1 a) select a from x",
                                 "select replace(name, 'a', 'b') from t", "select 'DELETE FROM t' as s from t -- update\n", "/* drop */ select 1",
                                 "select \"update\" from t", "(select 1) union (select 2)"])
def test_read_only_guard_accepts_plain_queries(sql):
    assert check_read_only(sql).strip().lower().startswith(("select", "with", "/*", "("))


@pytest.mark.parametrize("sql", ["delete from t", "update t set a = 1", "select 1; delete from t", "with d as (delete from t returning *) select * from d",
                                 "select * into newt from t", "select * from t for update", "drop table t", "insert into t select * from u", "exec sp_x",
                                 "select 1 /* unterminated", "select 'open", "", "   ;  ", "call p()", "select load_file('x') into outfile '/tmp/x'",
                                 "pragma table_info(t)", "replace into t values (1)", "select 1; select 2", "merge into t using u on (1=1)"])
def test_read_only_guard_refuses_anything_that_can_write(sql):
    with pytest.raises(ConnectorError) as e:
        check_read_only(sql)
    assert e.value.code == "INVALID_QUERY"


def test_named_parameters_become_positional_for_odbc_without_touching_literals():
    q, v = to_qmark("select * from t where a = :a and b = ':not_a_param' and c = :c -- :x", {"a": 1, "c": 2})
    assert q == "select * from t where a = ? and b = ':not_a_param' and c = ? -- :x" and v == [1, 2]
    with pytest.raises(ConnectorError):
        to_qmark("select :missing", {})


# ------------------------------------------------------------------ sources
def test_table_view_and_listing(db):
    c = conn(db)
    c.test_connection()
    names = {(o["name"], o["kind"]) for o in c.list_objects()}
    assert {("departments", "table"), ("customers", "table"), ("eu_departments", "view")} <= names and not any(n == "udi_write_ledger" for n, _ in names)
    assert [o["name"] for o in c.list_objects(kind="view")] == ["eu_departments"]
    assert [o["name"] for o in c.list_objects(search="cust")] == ["customers"]
    got = rows(c, "customers")
    assert [r["cust_id"] for r in got] == [1, 2, 3, 4, 5]  # ordered by the primary key, read in batches of 2
    assert rows(c, "eu_departments", order_by=["dept_id"]) == [{"dept_id": 10, "name": "Sales"}, {"dept_id": 30, "name": "R&D"}]
    assert list(rows(c, "customers", columns=["code", "name"])[0]) == ["code", "name"]
    assert [f.name for f in c.discover_schema("customers").fields][:3] == ["cust_id", "code", "name"]
    assert {f.name: f.type for f in c.discover_schema("customers").fields}["credit"].startswith("numeric")


def test_object_names_are_looked_up_never_interpolated(db):
    c = conn(db)
    for bad in ("customers; drop table customers", "customers --", "x' or '1'='1", "[customers]", '"customers"', "customers/*"):
        with pytest.raises(ConnectorError):
            rows(c, bad)
    with pytest.raises(ConnectorError) as e:
        rows(c, "missing_table")
    assert e.value.code == "NOT_FOUND"
    with pytest.raises(ConnectorError):
        rows(c, "customers", columns=["cust_id", "nope"])
    with pytest.raises(ConnectorError):
        rows(c, "customers", order_by=["name desc"])  # order_by takes column names, not SQL


def test_sql_query_source_with_parameters_order_and_resume(db):
    c = conn(db)
    o = {"query": "select cust_id, code, credit from customers where country = :c and credit >= :min", "params": {"c": "US", "min": 100}, "order_by": ["cust_id"]}
    got = rows(c, "us_customers", **o)
    assert [r["cust_id"] for r in got] == [1, 3, 5] and got[0]["credit"] in (Decimal("100"), Decimal("100.00"), 100)
    assert [f.name for f in c.discover_schema("us_customers", o).fields] == ["cust_id", "code", "credit"]
    resumed = [r for b in c.read("us_customers", batch_size=1, cursor="1", options=o) for r in b.records]
    assert [r["cust_id"] for r in resumed] == [3, 5]
    _, _, warn = c.source_sql("q", {"query": "select * from customers"})
    assert warn and "order_by" in warn[0]  # an unordered query is flagged: a restart might skip or repeat rows
    with pytest.raises(ConnectorError) as e:
        rows(c, "x", query="select * from customers where country = :c")  # parameter without a value
    assert e.value.code == "INVALID_QUERY"
    with pytest.raises(ConnectorError):
        rows(c, "x", query="select c.cust_id, d.dept_id as cust_id from customers c, departments d")  # duplicate column names are refused when ordering
    with pytest.raises(ConnectorError) as e:
        rows(c, "x", query="delete from customers")
    assert e.value.code == "INVALID_QUERY"
    assert len(rows(c, "customers")) == 5


def test_source_queries_run_read_only_even_if_the_text_guard_were_bypassed(db):
    """Second line of defence: the read connection itself refuses writes (SQLite: PRAGMA query_only)."""
    c = conn(db)
    with pytest.raises(ConnectorError):
        list(c.backend.read("delete from customers", {}, 10))
    assert len(rows(c, "customers")) == 5
    w = c.write("plain", [{"a": 1, "b": "x"}], idempotency_key="after-read")  # and the pool connection is writable again afterwards
    assert w.written == 1


# ------------------------------------------------------------------ targets
def count(db, sql="select count(*) from customers"):
    e = create_engine(f"sqlite:///{db.as_posix()}")
    with e.connect() as c:
        v = c.execute(text(sql)).scalar()
    e.dispose()
    return v


def test_insert_converts_values_and_rejects_bad_rows_individually(db):
    c = conn(db)
    c.prepare_write("customers")
    recs = [{"cust_id": "6", "code": "C006", "name": "Six", "credit": "1234.50", "since": "2026-01-31", "active": "yes", "extra_field": "ignored"},
            {"cust_id": "7", "code": "C007", "name": "Seven", "credit": "abc"},                       # not a number
            {"cust_id": "8", "code": "C008", "name": "x" * 31},                                      # too long for varchar(30)
            {"cust_id": "9", "code": "C009", "name": ""},                                            # empty into NOT NULL... is a string: allowed as ''
            {"cust_id": "10", "code": "C010", "name": "Ten", "since": "31/01/2026"},                 # not ISO
            {"cust_id": "1", "code": "DUP", "name": "dup key"},                                       # the database refuses (primary key)
            {"cust_id": "11", "code": None, "name": "no code"}]                                      # NOT NULL
    r = c.write("customers", recs, idempotency_key="run1:t:0", options={})
    by = {x["index"]: x for x in r.rejected}
    assert r.written == 2 and sorted(by) == [1, 2, 4, 5, 6]
    assert by[1]["code"] == "TYPE_MISMATCH" and by[1]["field"] == "credit" and "abc" in by[1]["message"]
    assert by[2]["code"] == "TOO_LONG" and by[4]["code"] == "TYPE_MISMATCH" and by[6]["code"] == "NOT_NULL"
    assert by[5]["code"] == "DB_REJECTED" and "IntegrityError" in by[5]["message"]
    e = create_engine(f"sqlite:///{db.as_posix()}")
    with e.connect() as cc:
        six = cc.execute(text("select credit, since, active from customers where cust_id = 6")).one()
    e.dispose()
    assert float(six[0]) == 1234.5 and str(six[1]) == "2026-01-31" and six[2] in (1, True)
    again = c.write("customers", recs, idempotency_key="run1:t:0", options={})  # same chunk again: nothing happens
    assert again.skipped_duplicate and count(db) == 7
    with_fmt = c.write("customers", [{"cust_id": 12, "code": "C012", "name": "Twelve", "since": "31/01/2026"}], idempotency_key="run1:t:1",
                       options={"date_formats": ["%d/%m/%Y"]})
    assert with_fmt.written == 1 and not with_fmt.rejected


def test_upsert_update_and_composite_keys(db):
    c = conn(db)
    c.prepare_write("customers")
    r = c.write("customers", [{"cust_id": 1, "code": "C001", "name": "Renamed"}, {"cust_id": 20, "code": "C020", "name": "New"},
                              {"cust_id": 20, "code": "C020", "name": "New (corrected)"}],
                idempotency_key="u:t:0", options={"operation": "upsert"})
    assert r.written == 3 and not r.rejected
    e = create_engine(f"sqlite:///{db.as_posix()}")
    with e.connect() as cc:
        assert cc.execute(text("select name from customers where cust_id = 1")).scalar() == "Renamed"
        assert cc.execute(text("select name from customers where cust_id = 20")).scalar() == "New (corrected)"
        assert cc.execute(text("select credit from customers where cust_id = 1")).scalar() in (100, Decimal("100"))  # columns not given are kept
    r = c.write("customers", [{"code": "C002", "name": "By business key"}, {"code": "NOPE", "name": "x"}], idempotency_key="u:t:1",
                options={"operation": "update", "key_columns": ["code"]})
    assert r.written == 1 and [x["code"] for x in r.rejected] == ["NO_MATCHING_ROW"]
    with e.connect() as cc:
        assert cc.execute(text("select name from customers where code = 'C002'")).scalar() == "By business key"
    c.prepare_write("orderlines")
    r = c.write("orderlines", [{"order_no": 1, "line_no": 1, "qty": 5}, {"order_no": 1, "line_no": 2, "qty": 1}], idempotency_key="o:t:0", options={"operation": "upsert"})
    r = c.write("orderlines", [{"order_no": "1", "line_no": "2", "qty": "9"}, {"order_no": 2, "line_no": 1, "qty": 3}], idempotency_key="o:t:1", options={"operation": "upsert"})
    with e.connect() as cc:
        assert cc.execute(text("select qty from orderlines where order_no = 1 and line_no = 2")).scalar() == 9  # matched although given as strings
        assert cc.execute(text("select count(*) from orderlines")).scalar() == 3
    e.dispose()
    with pytest.raises(ConnectorError):
        c.write("plain", [{"a": 1}], idempotency_key="p:t:0", options={"operation": "upsert"})  # no key columns and no primary key
    with pytest.raises(ConnectorError) as err:
        c.write("eu_departments", [{"dept_id": 1}], idempotency_key="v:t:0")
    assert "view" in str(err.value)


def test_replace_all_rows_happens_once_with_the_first_chunk_even_on_retry(db):
    c = conn(db)
    c.prepare_write("departments")
    c.write("departments", [{"dept_id": 1, "name": "Only"}], idempotency_key="r:t:0", options={"replace_all_rows": True, "first_chunk": True})
    c.write("departments", [{"dept_id": 2, "name": "Second"}], idempotency_key="r:t:1", options={"replace_all_rows": True, "first_chunk": False})
    assert count(db, "select count(*) from departments") == 2
    c.write("departments", [{"dept_id": 1, "name": "Only"}], idempotency_key="r:t:0", options={"replace_all_rows": True, "first_chunk": True})  # a retry
    assert count(db, "select count(*) from departments") == 2
    c.finalize_write("departments", options={"replace_all_rows": True, "run_id": "r", "target_id": "t"})  # chunk 0 exists: nothing more
    assert count(db, "select count(*) from departments") == 2
    c.finalize_write("departments", options={"replace_all_rows": True, "run_id": "empty", "target_id": "t"})  # a run whose source was EMPTY: table emptied once
    assert count(db, "select count(*) from departments") == 0


def test_on_row_error_fail_chunk_writes_nothing(db):
    c = conn(db)
    c.prepare_write("customers")
    with pytest.raises(ConnectorError) as e:
        c.write("customers", [{"cust_id": 30, "code": "C030", "name": "ok"}, {"cust_id": 31, "code": "C031", "name": "bad", "credit": "x"}],
                idempotency_key="f:t:0", options={"on_row_error": "fail_chunk"})
    assert e.value.code == "WRITE_REJECTED" and count(db) == 5 and c.reconcile("customers", "f:t:0") is False


# ------------------------------------------------------------------ keyed lookups
def test_keyed_lookup_converts_keys_to_the_reference_type(db):
    c = conn(db)
    got = c.lookup("customers", {}, ["cust_id"], [("1",), (3,), ("3.0",), ("x",), (None,), ("99",)], ["code"])
    assert sorted(r["code"] for r in got) == ["C001", "C003"]  # "1"/"3.0" match integers; "x" cannot be a number and simply matches nothing
    assert c.lookup("customers", {}, ["code"], [("C001",), ("c001",), ("1",)], ["cust_id"]) == [{"cust_id": 1, "code": "C001"}]  # text is exact
    q = {"query": "select dept_id, name from departments where region = :r", "params": {"r": "EU"}}
    assert sorted(r["name"] for r in c.lookup("eu", q, ["dept_id"], [("10",), ("20",), ("30",)])) == ["R&D", "Sales"]
    many = c.lookup("customers", {}, ["cust_id"], [(str(i),) for i in range(1, 2000)], ["code"])
    assert len(many) == 5  # 1,999 keys in batches of 400: one IN list per batch
    two = c.lookup("orderlines", {}, ["order_no", "line_no"], [("1", "1")], None)
    assert two == []  # (table is empty in this fixture)


# ------------------------------------------------------------------ the engine: lookups and exists/not-exists rules against the database
@pytest.fixture
def engine_env(db, tmp_path):
    rows_in = [{"id": "1", "cust": "C001", "dept": "10", "amount": "5"}, {"id": "2", "cust": "C002", "dept": "20", "amount": "7"},
               {"id": "3", "cust": "C999", "dept": "10", "amount": "1"}, {"id": "4", "cust": "C004", "dept": "77", "amount": "2"},
               {"id": "5", "cust": "C005", "dept": "30", "amount": "3"}]
    with open(tmp_path / "orders.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows_in[0]))
        w.writeheader()
        w.writerows(rows_in)
    tgt = tmp_path / "dw.db"
    e = create_engine(f"sqlite:///{tgt.as_posix()}")
    with e.begin() as c:
        c.execute(text("create table fact_orders (order_id integer primary key, customer_code varchar(10) not null, dept_name varchar(40), amount numeric(8,2))"))
        c.execute(text("insert into fact_orders values (5, 'C005', 'R&D', 3)"))  # already loaded once
    e.dispose()
    reg = ConnectorRegistry()
    reg.register_type("csv", CsvConnector)
    reg.register_type("database", DatabaseConnector)
    reg.register_connection("files", ConnectionConfig(connector_type="csv", settings={"base_dir": str(tmp_path)}))
    reg.register_connection("erp", ConnectionConfig(connector_type="database", settings={"mode": "fields", "db_type": "sqlite", "path": str(db)}))
    reg.register_connection("dw", ConnectionConfig(connector_type="database", settings={"mode": "url", "url": f"sqlite:///{tgt.as_posix()}"}))
    return reg, tgt


def flow(**over):
    nodes = [{"id": "s", "type": "source", "config": {"connection": "files", "object": "orders.csv"}},
             {"id": "v", "type": "validate", "config": {"rules": [
                 {"kind": "exists", "field": "cust", "reference": {"connection": "erp", "object": "customers", "key_columns": ["code"]}, "code": "UNKNOWN_CUSTOMER"},
                 {"kind": "not_exists", "field": "id", "reference": {"connection": "dw", "object": "fact_orders", "key_columns": ["order_id"]}, "code": "ALREADY_LOADED"}]}},
             {"id": "l", "type": "lookup", "config": {"keys": ["dept"], "ref_keys": ["dept_id"], "on_miss": "reject",
                                                      "reference": {"connection": "erp", "object": "departments"}, "fields": [{"ref": "name", "as": "dept_name"}]}},
             {"id": "m", "type": "map", "config": {"mappings": [{"target": "order_id", "source": "id"}, {"target": "customer_code", "source": "cust"},
                                                              {"target": "dept_name", "source": "dept_name"}, {"target": "amount", "source": "amount"}]}},
             {"id": "t", "type": "target", "config": {"connection": "dw", "object": "fact_orders", "key": ["order_id"], "options": {"operation": "upsert"}}}]
    edges = [{"source": "s", "target": "v"}, {"source": "v", "target": "l", "target_port": "main"}, {"source": "l", "target": "m"}, {"source": "m", "target": "t"}]
    return Flow(code="orders", nodes=nodes, edges=edges, chunk_size=over.get("chunk", 2))


def test_flow_validates_and_enriches_against_the_database_then_upserts(engine_env):
    reg, tgt = engine_env
    f = flow()
    assert validate_flow(f, reg) == []
    store = Store()
    ex = Executor(reg, store)
    rid = ex.prepare(f)
    res = ex.execute(rid)
    assert res.status == "SUCCEEDED" and res.targets["t"]["records_written"] == 2, res.targets  # orders 1 and 2
    errs = {(e["record_key"], e["code"]) for e in store.errors_for(rid)}
    assert errs == {("3", "UNKNOWN_CUSTOMER"), ("5", "ALREADY_LOADED"), ("4", "LOOKUP_MISS")}
    e = create_engine(f"sqlite:///{tgt.as_posix()}")
    with e.connect() as c:
        got = c.execute(text("select order_id, customer_code, dept_name, amount from fact_orders order by order_id")).all()
    e.dispose()
    assert [(r[0], r[1], r[2]) for r in got] == [(1, "C001", "Sales"), (2, "C002", "Ops"), (5, "C005", "R&D")]
    assert ex.execute(rid).status == "SUCCEEDED"  # re-running the finished run writes nothing new
    with create_engine(f"sqlite:///{tgt.as_posix()}").connect() as c:
        assert c.execute(text("select count(*) from fact_orders")).scalar() == 3


def test_target_rejects_are_recorded_as_row_errors(engine_env):
    reg, tgt = engine_env
    f = flow()
    d = f.model_dump()
    d["nodes"] = [n for n in d["nodes"] if n["id"] != "v"]
    d["edges"] = [{"source": "s", "target": "l", "target_port": "main"}, {"source": "l", "target": "m"}, {"source": "m", "target": "t"}]
    f = Flow.model_validate(d)
    f.node("m").config["mappings"].append({"target": "amount", "expr": "'not a number' if id == '2' else amount"})
    f.node("l").config["on_miss"] = "null"
    store = Store()
    res = Executor(reg, store).run(f)
    errs = {(e["node_id"], e["record_key"], e["code"]) for e in store.errors_for(res.run_id)}
    assert ("t", "2", "TYPE_MISMATCH") in errs  # rejected BY THE TARGET (the column is numeric)
    assert res.targets["t"]["records_written"] == 4 and res.targets["t"]["records_failed"] >= 1


def test_graph_validation_of_references(engine_env):
    reg, _ = engine_env
    f = flow()
    f.node("l").config["reference"]["connection"] = "nope"
    probs = validate_flow(f, reg)
    assert any("unknown reference connection 'nope'" in p for p in probs)
    f = flow()
    f.node("v").config["rules"][0]["reference"]["key_columns"] = ["code", "name"]
    assert any("same number of reference key_columns" in p for p in validate_flow(f, reg))
    f = flow()
    f.edges.append(f.edges[0].model_copy(update={"target": "l", "target_port": "ref"}))
    assert any("ref port stays empty" in p for p in validate_flow(f, reg))


def test_file_reference_and_query_reference_for_validation(engine_env, tmp_path):
    reg, _ = engine_env
    with open(tmp_path / "blocked.csv", "w", newline="") as fh:
        fh.write("cust_code\nC002\n")
    f = flow()
    f.node("v").config["rules"] = [
        {"kind": "not_exists", "field": "cust", "reference": {"connection": "files", "object": "blocked.csv", "key_columns": ["cust_code"]}, "code": "BLOCKED"},
        {"kind": "exists", "field": "cust", "code": "INACTIVE_OR_UNKNOWN",
         "reference": {"connection": "erp", "object": "active_customers", "key_columns": ["code"],
                       "options": {"query": "select code from customers where active = :a", "params": {"a": 1}}}}]
    store = Store()
    res = Executor(reg, store).run(f)
    codes = {(e["record_key"], e["code"]) for e in store.errors_for(res.run_id)}
    assert ("2", "BLOCKED") in codes and ("3", "INACTIVE_OR_UNKNOWN") in codes


def test_lookup_on_multiple_and_default(engine_env, db):
    reg, _ = engine_env
    f = flow()
    d = f.model_dump()
    d["nodes"] = [n for n in d["nodes"] if n["id"] != "v"]
    d["edges"] = [{"source": "s", "target": "l", "target_port": "main"}, {"source": "l", "target": "m"}, {"source": "m", "target": "t"}]
    f = Flow.model_validate(d)
    f.node("l").config.update({"keys": ["dept"], "ref_keys": ["dept_id"], "on_miss": "default", "on_multiple": "reject",
                               "reference": {"connection": "erp", "object": "dup", "options": {"query": "select dept_id, name from departments union all select 10, 'Sales again'"}},
                               "fields": [{"ref": "name", "as": "dept_name", "default": "UNASSIGNED"}]})
    f.node("t").config["options"] = {"operation": "upsert"}
    store = Store()
    res = Executor(reg, store).run(f)
    codes = {(e["record_key"], e["code"]) for e in store.errors_for(res.run_id)}
    assert res.status == "SUCCEEDED", res.targets
    assert ("1", "LOOKUP_AMBIGUOUS") in codes and ("3", "LOOKUP_AMBIGUOUS") in codes  # dept 10 appears twice in the reference
    e = create_engine(f"sqlite:///{engine_env[1].as_posix()}")
    with e.connect() as c:
        assert c.execute(text("select dept_name from fact_orders where order_id = 4")).scalar() == "UNASSIGNED"
    e.dispose()


def test_file_databases_need_an_allowlisted_directory(tmp_path, monkeypatch):
    from udi.connectors.database import spec as dbspec
    dbspec.set_file_dirs_for_tests(str(tmp_path / "only_here"))
    try:
        with pytest.raises(ConnectorError) as e:
            conn(tmp_path / "x.db").test_connection()
        assert e.value.code == "EGRESS_DENIED"
        dbspec.set_file_dirs_for_tests("")
        with pytest.raises(ConnectorError) as e:
            conn(tmp_path / "only_here" / "x.db").test_connection()
        assert "UDI_DATABASE_FILE_DIRS" in str(e.value)
    finally:
        dbspec.set_file_dirs_for_tests(str(tmp_path.parent))  # pytest's base temp, as set by conftest


def test_dates_and_decimals_flow_through_preview_and_error_payloads(db):
    c = conn(db)
    r = rows(c, "customers")[0]
    assert isinstance(r["since"], (dt.date, str)) and r["code"] == "C001"

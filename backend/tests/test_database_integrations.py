"""End-to-end database integrations run through the real engine (Executor), against real SQLite databases and real files:

    DB -> DB      source is a table, a view or a SQL query (with :parameters); target insert / upsert / update / replace all rows
    DB -> file    table, view or SQL query into CSV (overwrite / append) and XML
    file -> DB    CSV, JSON Lines, Excel and XML into a table, with type conversion, per-row rejects and re-runs

Every test checks the data that actually landed (read back from the target database or file), not only the run's counters.
Server databases (PostgreSQL, Oracle, SQL Server, MySQL) are not available here; their connection building is in test_database_modes.py."""
import csv
import json
import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text

from udi.connectors.csv_connector import CsvConnector
from udi.connectors.database import DatabaseConnector
from udi.connectors.excel_connector import ExcelConnector
from udi.connectors.json_connector import JsonConnector
from udi.connectors.xml_connector import XmlConnector
from udi.engine.executor import Executor, FlowInvalid
from udi.engine.graph import Flow, validate_flow
from udi.engine.store import Store
from udi.sdk import ConnectionConfig, ConnectorRegistry


# ================================================================================================ fixtures
def _sql(path, *stmts, params=None):
    e = create_engine(f"sqlite:///{path.as_posix()}")
    with e.begin() as c:
        for s in stmts:
            c.execute(text(s), params or {})
    e.dispose()


def q(path, sql):
    """Read back from a database file: list of tuples."""
    e = create_engine(f"sqlite:///{path.as_posix()}")
    with e.connect() as c:
        out = [tuple(r) for r in c.execute(text(sql)).all()]
    e.dispose()
    return out


@pytest.fixture
def env(tmp_path):
    """erp.db (source system), dw.db (target system), a files/ directory, and a registry with every connection."""
    erp, dw, files = tmp_path / "erp.db", tmp_path / "dw.db", tmp_path / "files"
    files.mkdir()
    _sql(erp,
         "create table customers (cust_id integer primary key, code varchar(10) not null unique, name varchar(60) not null, "
         "credit numeric(10,2), since date, active boolean not null default 1, country varchar(2))",
         "create table orders (order_id integer primary key, cust_id integer not null, order_date date not null, amount numeric(10,2) not null)",
         "create table events (seq integer, note varchar(20))",  # no primary key
         "create view v_active_customers as select cust_id, code, name, country from customers where active = 1",
         "create view v_customer_totals as select c.code, count(o.order_id) as orders, sum(o.amount) as total "
         "from customers c join orders o on o.cust_id = c.cust_id group by c.code")
    custs = [(1, "C001", "Acme Ltd", "1500.50", "2024-01-15", 1, "US"), (2, "C002", "Globex", "200.00", "2024-03-01", 1, "GB"),
             (3, "C003", "Initech", None, "2024-06-30", 0, "US"), (4, "C004", "Umbrella", "99.99", None, 1, "DE"),
             (5, "C005", "Hooli", "0", "2025-02-28", 1, "US")]
    for c in custs:
        _sql(erp, "insert into customers values (:a, :b, :c, :d, :e, :f, :g)", params=dict(zip("abcdefg", c)))
    for o in [(101, 1, "2025-01-05", "10.00"), (102, 1, "2025-01-06", "15.50"), (103, 2, "2025-01-07", "7.25"), (104, 4, "2025-02-01", "100.00"),
              (105, 5, "2025-02-02", "1.00"), (106, 5, "2025-02-03", "2.00")]:
        _sql(erp, "insert into orders values (:a, :b, :c, :d)", params=dict(zip("abcd", o)))
    _sql(dw,
         "create table dim_customer (customer_id integer primary key, code varchar(10) not null unique, name varchar(30) not null, "
         "credit numeric(10,2), since date, country varchar(2), loaded_by varchar(20))",
         "create table customer_totals (code varchar(10) primary key, orders integer not null, total numeric(12,2) not null)",
         "create table stage_orders (order_id integer primary key, customer_code varchar(10) not null, order_date date not null, "
         "amount numeric(10,2) not null, is_large boolean)",
         "create table event_log (seq integer, note varchar(20))",
         "create view v_dim as select * from dim_customer")

    reg = ConnectorRegistry()
    for t, cls in (("database", DatabaseConnector), ("csv", CsvConnector), ("json", JsonConnector), ("excel", ExcelConnector), ("xml", XmlConnector)):
        reg.register_type(t, cls)
    reg.register_connection("erp", ConnectionConfig(connector_type="database", settings={"mode": "fields", "db_type": "sqlite", "path": str(erp)}))
    reg.register_connection("dw", ConnectionConfig(connector_type="database", settings={"mode": "jdbc", "jdbc_url": f"jdbc:sqlite:{dw.as_posix()}"}))
    for t in ("csv", "json", "excel", "xml"):
        reg.register_connection(t, ConnectionConfig(connector_type=t, settings={"base_dir": str(files)}))
    return {"reg": reg, "erp": erp, "dw": dw, "files": files}


def build(source: dict, target: dict, *middle: dict, chunk: int = 2, code: str = "it") -> Flow:
    """source -> [middle steps in order] -> target."""
    nodes = [{"id": "s", "type": "source", "config": source}, *middle, {"id": "t", "type": "target", "config": target}]
    ids = [n["id"] for n in nodes]
    return Flow(code=code, nodes=nodes, edges=[{"source": a, "target": b} for a, b in zip(ids, ids[1:])], chunk_size=chunk)


def mapping(*pairs, keep=False) -> dict:
    """mapping(("target", "source_field"), ("target2", "=expression"), ...)"""
    ms = [{"target": t, "expr": s[1:]} if s.startswith("=") else {"target": t, "source": s} for t, s in pairs]
    return {"id": "m", "type": "map", "config": {"mappings": ms, "keep_unmapped": keep}}


def run(env, flow: Flow, store: Store | None = None):
    assert validate_flow(flow, env["reg"]) == [], validate_flow(flow, env["reg"])
    store = store or Store()
    res = Executor(env["reg"], store).run(flow)
    return res, store, store.errors_for(res.run_id)


CUST_TO_DIM = mapping(("customer_id", "cust_id"), ("code", "code"), ("name", "name"), ("credit", "credit"), ("since", "since"), ("country", "country"))


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# ================================================================================================ DB -> DB
class TestDbToDb:
    def test_table_source_inserts_every_row_with_types_kept(self, env):
        res, _, errs = run(env, build({"connection": "erp", "object": "customers", "options": {"source_type": "table"}},
                                      {"connection": "dw", "object": "dim_customer", "key": ["customer_id"]}, CUST_TO_DIM))
        assert res.status == "SUCCEEDED" and errs == []
        assert res.targets["t"]["records_written"] == 5
        got = q(env["dw"], "select customer_id, code, name, credit, since, country from dim_customer order by customer_id")
        assert [r[:3] for r in got] == [(1, "C001", "Acme Ltd"), (2, "C002", "Globex"), (3, "C003", "Initech"), (4, "C004", "Umbrella"), (5, "C005", "Hooli")]
        assert float(got[0][3]) == 1500.5 and str(got[0][4]) == "2024-01-15"
        assert got[2][3] is None and got[3][4] is None  # NULLs stay NULL (not '', not 'None')

    def test_rerunning_a_finished_run_writes_nothing_twice(self, env):
        f = build({"connection": "erp", "object": "customers"}, {"connection": "dw", "object": "dim_customer", "key": ["customer_id"]}, CUST_TO_DIM)
        store = Store()
        ex = Executor(env["reg"], store)
        rid = ex.prepare(f)
        assert ex.execute(rid).status == "SUCCEEDED"
        assert ex.execute(rid).status == "SUCCEEDED"  # same run again (e.g. a worker redelivery)
        assert q(env["dw"], "select count(*) from dim_customer") == [(5,)]

    def test_view_source_upserts_into_the_target(self, env):
        _sql(env["dw"], "insert into dim_customer (customer_id, code, name, country, loaded_by) values (1, 'C001', 'Old name', 'XX', 'manual')")
        f = build({"connection": "erp", "object": "v_active_customers", "options": {"source_type": "view", "order_by": ["cust_id"]}},
                  {"connection": "dw", "object": "dim_customer", "key": ["customer_id"], "options": {"operation": "upsert"}},
                  mapping(("customer_id", "cust_id"), ("code", "code"), ("name", "name"), ("country", "country")))
        res, _, errs = run(env, f)
        assert res.status == "SUCCEEDED" and errs == []
        got = q(env["dw"], "select customer_id, name, country, loaded_by from dim_customer order by customer_id")
        assert [r[0] for r in got] == [1, 2, 4, 5]  # customer 3 is inactive: not in the view
        assert got[0] == (1, "Acme Ltd", "US", "manual")  # updated in place; a column the flow does not write keeps its value

    def test_view_listed_and_readable_but_never_a_target(self, env):
        c = env["reg"].open("dw")
        assert ("v_dim", "view") in {(o["name"], o["kind"]) for o in c.list_objects()}
        assert c.backend.describe("v_dim").kind == "view"  # regression: SQLAlchemy's has_table() is True for views, which made views look like tables
        assert c.backend.describe("dim_customer").kind == "table"
        c.close()
        f = build({"connection": "erp", "object": "customers"}, {"connection": "dw", "object": "v_dim", "key": ["customer_id"]}, CUST_TO_DIM)
        res, store, _ = run(env, f)
        assert res.status == "FAILED" and "a target must be a table" in res.targets["t"]["error"]  # UDI's own check, before anything is written
        assert q(env["dw"], "select count(*) from dim_customer") == [(0,)]

    def test_aggregating_view_source_into_a_summary_table(self, env):
        res, _, errs = run(env, build({"connection": "erp", "object": "v_customer_totals", "options": {"source_type": "view", "order_by": ["code"]}},
                                      {"connection": "dw", "object": "customer_totals", "key": ["code"]}))
        assert res.status == "SUCCEEDED" and errs == []
        got = {r[0]: (r[1], float(r[2])) for r in q(env["dw"], "select code, orders, total from customer_totals")}
        assert got == {"C001": (2, 25.5), "C002": (1, 7.25), "C004": (1, 100.0), "C005": (2, 3.0)}

    def test_sql_query_source_with_parameters_and_join(self, env):
        src = {"connection": "erp", "object": "us_orders", "options": {
            "source_type": "query",
            "query": "select o.order_id, c.code as customer_code, o.order_date, o.amount from orders o join customers c on c.cust_id = o.cust_id "
                     "where c.country = :country and o.amount >= :min_amount",
            "params": {"country": "US", "min_amount": "2"}, "order_by": ["order_id"]}}
        f = build(src, {"connection": "dw", "object": "stage_orders", "key": ["order_id"]},
                  mapping(("order_id", "order_id"), ("customer_code", "customer_code"), ("order_date", "order_date"), ("amount", "amount"),
                          ("is_large", "=float(amount) >= 10")))
        res, _, errs = run(env, f)
        assert res.status == "SUCCEEDED" and errs == []
        got = q(env["dw"], "select order_id, customer_code, amount, is_large from stage_orders order by order_id")
        assert [(r[0], r[1]) for r in got] == [(101, "C001"), (102, "C001"), (106, "C005")]  # US customers, amount >= 2
        assert [bool(r[3]) for r in got] == [True, True, False]

    def test_sql_query_source_updates_existing_rows_by_business_key(self, env):
        run(env, build({"connection": "erp", "object": "customers"}, {"connection": "dw", "object": "dim_customer", "key": ["customer_id"]}, CUST_TO_DIM))
        _sql(env["erp"], "insert into customers (cust_id, code, name, country) values (9, 'C009', 'Not in DW yet', 'US')")
        src = {"connection": "erp", "object": "credit_changes", "options": {
            "query": "select code, credit * 2 as credit from customers where country = :c", "params": {"c": "US"}, "order_by": ["code"]}}
        f = build(src, {"connection": "dw", "object": "dim_customer", "key": ["code"], "options": {"operation": "update", "key_columns": ["code"]}})
        res, _, errs = run(env, f)
        assert res.status == "SUCCEEDED"
        assert [(e["record_key"], e["code"]) for e in errs] == [("C009", "NO_MATCHING_ROW")]  # update never inserts
        got = dict(q(env["dw"], "select code, credit from dim_customer"))
        assert float(got["C001"]) == 3001.0 and got["C003"] is None and float(got["C005"]) == 0.0
        assert float(got["C002"]) == 200.0  # GB: not selected by the query, unchanged
        assert q(env["dw"], "select count(*) from dim_customer") == [(5,)]

    def test_source_columns_subset_and_where_filter(self, env):
        f = build({"connection": "erp", "object": "customers", "where": "country == 'US'", "options": {"columns": ["cust_id", "code", "name", "country"]}},
                  {"connection": "dw", "object": "dim_customer", "key": ["customer_id"]},
                  mapping(("customer_id", "cust_id"), ("code", "code"), ("name", "name"), ("loaded_by", "='udi'")))
        res, _, errs = run(env, f)
        assert res.status == "SUCCEEDED" and errs == []
        assert q(env["dw"], "select customer_id, credit, loaded_by from dim_customer order by 1") == [(1, None, "udi"), (3, None, "udi"), (5, None, "udi")]

    def test_replace_all_rows_reloads_the_target_and_an_empty_source_empties_it(self, env):
        _sql(env["dw"], "insert into dim_customer (customer_id, code, name) values (77, 'OLD', 'Stale row')")
        tgt = {"connection": "dw", "object": "dim_customer", "key": ["customer_id"], "options": {"replace_all_rows": True}}
        res, _, _ = run(env, build({"connection": "erp", "object": "customers"}, tgt, CUST_TO_DIM))
        assert res.status == "SUCCEEDED" and [r[0] for r in q(env["dw"], "select customer_id from dim_customer order by 1")] == [1, 2, 3, 4, 5]
        empty = {"connection": "erp", "object": "none", "options": {"query": "select * from customers where 1 = 0", "order_by": ["cust_id"]}}
        res, _, _ = run(env, build(empty, tgt, CUST_TO_DIM))
        assert res.status == "SUCCEEDED" and q(env["dw"], "select count(*) from dim_customer") == [(0,)]

    def test_target_refuses_some_rows_and_writes_the_rest(self, env):
        _sql(env["erp"], "update customers set name = 'A name much longer than thirty characters' where cust_id = 2")
        res, _, errs = run(env, build({"connection": "erp", "object": "customers"},
                                      {"connection": "dw", "object": "dim_customer", "key": ["customer_id"]}, CUST_TO_DIM))
        assert res.status == "SUCCEEDED"
        assert [(e["node_id"], e["record_key"], e["code"], e["field"]) for e in errs] == [("t", "2", "TOO_LONG", "name")]
        assert res.targets["t"]["records_written"] == 4 and res.targets["t"]["records_failed"] == 1
        assert [r[0] for r in q(env["dw"], "select customer_id from dim_customer order by 1")] == [1, 3, 4, 5]

    def test_fail_chunk_writes_nothing_of_the_bad_chunk(self, env):
        _sql(env["erp"], "update customers set name = 'A name much longer than thirty characters' where cust_id = 2")
        res, _, _ = run(env, build({"connection": "erp", "object": "customers"},
                                   {"connection": "dw", "object": "dim_customer", "key": ["customer_id"], "options": {"on_row_error": "fail_chunk"}}, CUST_TO_DIM))
        assert res.status == "FAILED" and "fail_chunk" in res.targets["t"]["error"]
        assert q(env["dw"], "select count(*) from dim_customer") == [(0,)]  # chunk 1 = customers 1 and 2: neither written

    def test_table_without_primary_key_copies_with_explicit_order(self, env):
        for i in (3, 1, 2):
            _sql(env["erp"], "insert into events values (:s, :n)", params={"s": i, "n": f"event {i}"})
        res, _, _ = run(env, build({"connection": "erp", "object": "events", "options": {"order_by": ["seq"]}}, {"connection": "dw", "object": "event_log"}))
        assert res.status == "SUCCEEDED" and q(env["dw"], "select seq, note from event_log") == [(1, "event 1"), (2, "event 2"), (3, "event 3")]

    def test_an_interrupted_run_resumes_from_its_checkpoint_without_duplicates(self, env):
        f = build({"connection": "erp", "object": "customers"}, {"connection": "dw", "object": "dim_customer", "key": ["customer_id"]}, CUST_TO_DIM, chunk=1)
        store = Store()
        checks = {"n": 0}

        def stop_after_two_chunks():
            checks["n"] += 1
            return checks["n"] == 3  # 1st check: before the target starts; then one after each committed chunk

        ex = Executor(env["reg"], store, should_stop=stop_after_two_chunks)
        rid = ex.prepare(f)
        first = ex.execute(rid)
        assert first.status == "QUEUED" and q(env["dw"], "select count(*) from dim_customer") == [(2,)]
        assert Executor(env["reg"], store).resume(rid).status == "SUCCEEDED"
        assert [r[0] for r in q(env["dw"], "select customer_id from dim_customer order by 1")] == [1, 2, 3, 4, 5]


# ================================================================================================ DB -> file
class TestDbToFile:
    def test_table_to_csv(self, env):
        res, _, errs = run(env, build({"connection": "erp", "object": "customers", "options": {"source_type": "table"}},
                                      {"connection": "csv", "object": "customers.csv", "key": ["cust_id"]}))
        assert res.status == "SUCCEEDED" and errs == [] and res.targets["t"]["records_written"] == 5
        got = read_csv(env["files"] / "customers.csv")
        assert list(got[0]) == ["cust_id", "code", "name", "credit", "since", "active", "country"]  # the table's column order
        assert [r["code"] for r in got] == ["C001", "C002", "C003", "C004", "C005"]  # primary-key order
        assert float(got[0]["credit"]) == 1500.5 and got[0]["since"] == "2024-01-15"
        assert got[2]["credit"] == "" and got[3]["since"] == ""  # NULL -> empty cell, never "None"

    def test_view_to_csv_with_chosen_columns(self, env):
        res, _, _ = run(env, build({"connection": "erp", "object": "v_active_customers", "options": {"source_type": "view", "order_by": ["code"]}},
                                   {"connection": "csv", "object": "active.csv", "columns": ["code", "name"]}))
        assert res.status == "SUCCEEDED"
        assert read_csv(env["files"] / "active.csv") == [{"code": c, "name": n} for c, n in
                                                          [("C001", "Acme Ltd"), ("C002", "Globex"), ("C004", "Umbrella"), ("C005", "Hooli")]]

    def test_sql_query_to_csv_with_parameters_overwrite_and_append(self, env):
        src = {"connection": "erp", "object": "big_orders", "options": {
            "query": "select order_id, amount from orders where amount >= :min", "params": {"min": 10}, "order_by": ["order_id"]}}
        res, _, _ = run(env, build(src, {"connection": "csv", "object": "orders.csv"}))
        assert res.status == "SUCCEEDED" and [r["order_id"] for r in read_csv(env["files"] / "orders.csv")] == ["101", "102", "104"]
        run(env, build(src, {"connection": "csv", "object": "orders.csv"}))  # a new run overwrites (the default)
        assert len(read_csv(env["files"] / "orders.csv")) == 3
        run(env, build(src, {"connection": "csv", "object": "orders.csv", "write_mode": "append"}))
        assert [r["order_id"] for r in read_csv(env["files"] / "orders.csv")] == ["101", "102", "104"] * 2

    def test_sql_query_to_xml_document(self, env):
        src = {"connection": "erp", "object": "customer_orders", "options": {
            "query": "select c.code, c.name, o.order_id, o.amount from customers c join orders o on o.cust_id = c.cust_id", "order_by": ["order_id"]}}
        res, _, _ = run(env, build(src, {"connection": "xml", "object": "orders.xml", "options": {"root": "orders", "record": "order"},
                                         "columns": ["@order_id", "code", "name", "amount"]},
                                   mapping(("@order_id", "order_id"), ("code", "code"), ("name", "name"), ("amount", "amount"))))
        assert res.status == "SUCCEEDED"
        root = ET.parse(env["files"] / "orders.xml").getroot()  # one well-formed document
        assert root.tag == "orders" and [o.get("order_id") for o in root.findall("order")] == ["101", "102", "103", "104", "105", "106"]
        assert root.find("order").findtext("name") == "Acme Ltd"

    def test_empty_query_result_succeeds_with_nothing_written(self, env):
        src = {"connection": "erp", "object": "nothing", "options": {"query": "select * from orders where amount > 1000000", "order_by": ["order_id"]}}
        res, _, errs = run(env, build(src, {"connection": "csv", "object": "nothing.csv"}))
        assert res.status == "SUCCEEDED" and errs == [] and res.targets["t"]["records_written"] == 0

    def test_a_write_statement_as_source_query_fails_the_run_and_changes_nothing(self, env):
        for bad, why in (("delete from customers", "must be a SELECT"), ("select 1; delete from customers", "only ONE statement"),
                         ("update customers set name = 'x'", "must be a SELECT")):
            src = {"connection": "erp", "object": "q", "options": {"source_type": "query", "query": bad}}
            res, _, _ = run(env, build(src, {"connection": "csv", "object": "x.csv"}))
            assert res.status == "FAILED" and why in res.targets["t"]["error"], (bad, res.targets)
        assert q(env["erp"], "select count(*) from customers where name != 'x'") == [(5,)]
        assert not (env["files"] / "x.csv").exists()

    @pytest.mark.parametrize("options, message", [({"source_type": "procedure"}, "source_type"), ({"columns": ["cust_id", "no_such_column"]}, "no_such_column"),
                                                  ({"order_by": ["name desc"]}, "name desc")])
    def test_bad_source_settings_fail_with_a_clear_message(self, env, options, message):
        res, _, _ = run(env, build({"connection": "erp", "object": "customers", "options": options}, {"connection": "csv", "object": "x.csv"}))
        assert res.status == "FAILED" and message in res.targets["t"]["error"]

    def test_unknown_table_fails_with_not_found(self, env):
        res, _, _ = run(env, build({"connection": "erp", "object": "no_such_table"}, {"connection": "csv", "object": "x.csv"}))
        assert res.status == "FAILED" and "no_such_table" in res.targets["t"]["error"]


# ================================================================================================ file -> DB
ORDER_HEADER = ["order_id", "customer_code", "order_date", "amount", "is_large"]


class TestFileToDb:
    def test_csv_to_table_converts_text_to_column_types(self, env):
        write_csv(env["files"] / "orders.csv", ORDER_HEADER, [["1", "C001", "2025-03-01", "10.50", "true"], ["2", "C002", "2025-03-02", "3", "no"],
                                                              ["3", "C003", "2025-03-03", "-4.25", ""]])
        res, _, errs = run(env, build({"connection": "csv", "object": "orders.csv"}, {"connection": "dw", "object": "stage_orders", "key": ["order_id"]}))
        assert res.status == "SUCCEEDED" and errs == []
        got = q(env["dw"], "select order_id, typeof(order_id), amount, order_date, is_large from stage_orders order by 1")
        assert [(r[0], r[1]) for r in got] == [(1, "integer"), (2, "integer"), (3, "integer")]  # stored as numbers, not text
        assert [float(r[2]) for r in got] == [10.5, 3.0, -4.25] and str(got[0][3]) == "2025-03-01"
        assert [r[4] for r in got] == [1, 0, None]  # "true"/"no" -> boolean; empty -> NULL

    def test_csv_bad_rows_are_rejected_one_by_one_with_reasons(self, env):
        write_csv(env["files"] / "orders.csv", ORDER_HEADER, [
            ["1", "C001", "2025-03-01", "10", ""],           # good
            ["2", "C002", "2025-03-02", "ten", ""],          # amount not a number
            ["3", "C003", "01/03/2025", "1", ""],            # date not ISO
            ["4", "C0040000000", "2025-03-04", "1", ""],     # customer_code longer than varchar(10)
            ["5", "", "2025-03-05", "1", ""],                # empty TEXT cell: stored as '' (only number/date/boolean cells become NULL)
            ["6", "C006", "2025-03-06", "1", "maybe"],       # not a boolean
            ["1", "C001", "2025-03-07", "1", ""],            # duplicate primary key (refused by the database)
            ["8", "C008", "2025-03-08", "8", ""]])           # good
        res, _, errs = run(env, build({"connection": "csv", "object": "orders.csv"}, {"connection": "dw", "object": "stage_orders", "key": ["order_id"]}))
        assert res.status == "SUCCEEDED"
        by = {(e["record_key"], e["code"]) for e in errs}
        assert by == {("2", "TYPE_MISMATCH"), ("3", "TYPE_MISMATCH"), ("4", "TOO_LONG"), ("6", "TYPE_MISMATCH"), ("1", "DB_REJECTED")}
        assert {e["record_key"]: e["field"] for e in errs if e["code"] != "DB_REJECTED"} == {"2": "amount", "3": "order_date", "4": "customer_code", "6": "is_large"}
        assert all(e["message"] for e in errs) and '"order_id": "2"' in next(e["payload"] for e in errs if e["record_key"] == "2")  # the rejected row is kept
        assert res.targets["t"]["records_written"] == 3 and res.targets["t"]["records_failed"] == 5
        assert q(env["dw"], "select order_id, customer_code from stage_orders order by 1") == [(1, "C001"), (5, ""), (8, "C008")]

    def test_a_missing_required_column_is_rejected_as_not_null(self, env):
        write_csv(env["files"] / "orders.csv", ["order_id", "order_date", "amount"], [["1", "2025-03-01", "1"]])  # no customer_code at all
        res, _, errs = run(env, build({"connection": "csv", "object": "orders.csv"}, {"connection": "dw", "object": "stage_orders", "key": ["order_id"]}))
        assert [(e["code"], e["field"]) for e in errs] == [("NOT_NULL", "customer_code")] and q(env["dw"], "select count(*) from stage_orders") == [(0,)]

    def test_csv_date_formats_option_accepts_other_layouts(self, env):
        write_csv(env["files"] / "orders.csv", ORDER_HEADER, [["1", "C001", "31/01/2025", "1", ""], ["2", "C002", "2025-02-01", "1", ""]])
        res, _, errs = run(env, build({"connection": "csv", "object": "orders.csv"},
                                      {"connection": "dw", "object": "stage_orders", "key": ["order_id"], "options": {"date_formats": ["%d/%m/%Y"]}}))
        assert res.status == "SUCCEEDED" and errs == []
        assert [str(r[0]) for r in q(env["dw"], "select order_date from stage_orders order by order_id")] == ["2025-01-31", "2025-02-01"]

    def test_csv_upsert_a_second_file_updates_instead_of_duplicating(self, env):
        tgt = {"connection": "dw", "object": "stage_orders", "key": ["order_id"], "options": {"operation": "upsert"}}
        write_csv(env["files"] / "orders.csv", ORDER_HEADER, [["1", "C001", "2025-03-01", "10", ""], ["2", "C002", "2025-03-02", "20", ""]])
        run(env, build({"connection": "csv", "object": "orders.csv"}, tgt))
        write_csv(env["files"] / "orders.csv", ORDER_HEADER, [["2", "C002", "2025-03-02", "25", ""], ["3", "C003", "2025-03-03", "30", ""]])
        res, _, errs = run(env, build({"connection": "csv", "object": "orders.csv"}, tgt))
        assert res.status == "SUCCEEDED" and errs == []
        assert [(r[0], float(r[1])) for r in q(env["dw"], "select order_id, amount from stage_orders order by 1")] == [(1, 10.0), (2, 25.0), (3, 30.0)]

    def test_csv_headers_are_matched_to_columns_and_renamed_by_a_map(self, env):
        write_csv(env["files"] / "orders.csv", ["ORDER_ID", "Customer", "Date", "Amount", "ignored_extra"], [["1", "C001", "2025-03-01", "5", "x"]])
        f = build({"connection": "csv", "object": "orders.csv"}, {"connection": "dw", "object": "stage_orders", "key": ["order_id"]},
                  mapping(("ORDER_ID", "ORDER_ID"), ("customer_code", "Customer"), ("order_date", "Date"), ("amount", "Amount"), ("ignored_extra", "ignored_extra")))
        res, _, errs = run(env, f)
        assert res.status == "SUCCEEDED" and errs == []  # ORDER_ID matches order_id (any case); a field with no column is ignored
        assert q(env["dw"], "select order_id, customer_code from stage_orders") == [(1, "C001")]

    def test_csv_replace_all_rows(self, env):
        _sql(env["dw"], "insert into stage_orders values (99, 'OLD', '2020-01-01', 1, 0)")
        write_csv(env["files"] / "orders.csv", ORDER_HEADER, [["1", "C001", "2025-03-01", "10", ""]])
        res, _, _ = run(env, build({"connection": "csv", "object": "orders.csv"},
                                   {"connection": "dw", "object": "stage_orders", "key": ["order_id"], "options": {"replace_all_rows": True}}))
        assert res.status == "SUCCEEDED" and q(env["dw"], "select order_id from stage_orders") == [(1,)]

    def test_json_lines_with_nested_objects_to_table(self, env):
        with open(env["files"] / "customers.jsonl", "w", encoding="utf-8") as fh:
            for c in [{"id": 1, "code": "J001", "name": "Json One", "account": {"credit": 12.5, "since": "2025-01-01"}, "address": {"country": "FR"}},
                      {"id": 2, "code": "J002", "name": "Json Two", "account": {"credit": None, "since": None}, "address": {"country": "IT"}}]:
                fh.write(json.dumps(c) + "\n")
        f = build({"connection": "json", "object": "customers.jsonl"}, {"connection": "dw", "object": "dim_customer", "key": ["customer_id"]},
                  mapping(("customer_id", "id"), ("code", "code"), ("name", "name"), ("credit", "account_credit"), ("since", "account_since"),
                          ("country", "address_country")))  # nested JSON objects are flattened to parent_child
        res, _, errs = run(env, f)
        assert res.status == "SUCCEEDED" and errs == []
        got = q(env["dw"], "select customer_id, code, credit, since, country from dim_customer order by 1")
        assert got[0][:2] == (1, "J001") and float(got[0][2]) == 12.5 and str(got[0][3]) == "2025-01-01" and got[0][4] == "FR"
        assert got[1][2] is None and got[1][3] is None

    def test_excel_sheet_to_table(self, env):
        openpyxl = pytest.importorskip("openpyxl")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Orders"
        ws.append(ORDER_HEADER[:4])
        ws.append([1, "C001", "2025-03-01", 10.5])
        ws.append([2, "C002", "2025-03-02", Decimal("7")])
        wb.save(env["files"] / "orders.xlsx")
        res, _, errs = run(env, build({"connection": "excel", "object": "orders.xlsx", "options": {"sheet": "Orders"}},
                                      {"connection": "dw", "object": "stage_orders", "key": ["order_id"]}))
        assert res.status == "SUCCEEDED" and errs == []
        assert [(r[0], r[1], float(r[2])) for r in q(env["dw"], "select order_id, customer_code, amount from stage_orders order by 1")] == [(1, "C001", 10.5), (2, "C002", 7.0)]

    def test_xml_to_table(self, env):
        (env["files"] / "orders.xml").write_text(
            '<?xml version="1.0"?><orders>'
            '<order id="1"><customer>C001</customer><date>2025-03-01</date><amount>4.5</amount></order>'
            '<order id="2"><customer>C002</customer><date>2025-03-02</date><amount>6</amount></order></orders>', encoding="utf-8")
        f = build({"connection": "xml", "object": "orders.xml", "options": {"record": "order"}}, {"connection": "dw", "object": "stage_orders", "key": ["order_id"]},
                  mapping(("order_id", "@id"), ("customer_code", "customer"), ("order_date", "date"), ("amount", "amount")))
        res, _, errs = run(env, f)
        assert res.status == "SUCCEEDED" and errs == []
        assert [(r[0], r[1], float(r[2])) for r in q(env["dw"], "select order_id, customer_code, amount from stage_orders order by 1")] == [(1, "C001", 4.5), (2, "C002", 6.0)]

    def test_file_into_a_view_or_a_missing_table_fails_clearly(self, env):
        write_csv(env["files"] / "orders.csv", ORDER_HEADER, [["1", "C001", "2025-03-01", "10", ""]])
        res, _, _ = run(env, build({"connection": "csv", "object": "orders.csv"}, {"connection": "dw", "object": "v_dim"}))
        assert res.status == "FAILED" and "a target must be a table" in res.targets["t"]["error"]
        res, _, _ = run(env, build({"connection": "csv", "object": "orders.csv"}, {"connection": "dw", "object": "no_such_table"}))
        assert res.status == "FAILED" and "no_such_table" in res.targets["t"]["error"]

    def test_file_with_no_matching_columns_is_rejected_per_row(self, env):
        write_csv(env["files"] / "junk.csv", ["foo", "bar"], [["1", "2"]])
        res, _, errs = run(env, build({"connection": "csv", "object": "junk.csv"}, {"connection": "dw", "object": "event_log"}))
        assert [e["code"] for e in errs] == ["NO_COLUMNS"] and q(env["dw"], "select count(*) from event_log") == [(0,)]


# ================================================================================================ flow-level checks before any run
def test_flow_validation_catches_unknown_connections_before_running(env):
    f = build({"connection": "nope", "object": "customers"}, {"connection": "dw", "object": "dim_customer"})
    assert any("unknown connection 'nope'" in p for p in validate_flow(f, env["reg"]))
    with pytest.raises(FlowInvalid):
        Executor(env["reg"], Store()).prepare(f)

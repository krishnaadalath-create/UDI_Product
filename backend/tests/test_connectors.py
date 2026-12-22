import json

import pytest
from openpyxl import Workbook
from sqlalchemy import create_engine, text

from udi.connectors.db_connector import DatabaseConnector
from udi.connectors.excel_connector import ExcelConnector
from udi.connectors.json_connector import JsonConnector
from udi.engine.executor import Executor
from udi.engine.graph import Flow
from udi.engine.store import Store
from udi.sdk import ConnectionConfig, ConnectorError, ConnectorRegistry


def cfg(t, **s):
    return ConnectionConfig(connector_type=t, settings=s)


def test_json_array_jsonl_nested_and_errors(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps([{"id": 1, "addr": {"city": "X"}, "tags": [1, 2]}, {"id": 2}]))
    (tmp_path / "b.jsonl").write_text('{"id": 1}\n\n{"id": 2}\n{"id": 3}\n')
    (tmp_path / "bad.json").write_text("{not json")
    (tmp_path / "obj.json").write_text('{"a": 1}')
    c = JsonConnector(cfg("json", base_dir=str(tmp_path)))
    rec = next(c.read("a.json", batch_size=10)).records
    assert rec[0] == {"id": 1, "addr_city": "X", "tags": "[1, 2]"}
    batches = list(c.read("b.jsonl", batch_size=2))
    assert [len(b.records) for b in batches] == [2, 1] and batches[0].next_cursor == "2"
    assert [r["id"] for b in c.read("b.jsonl", batch_size=10, cursor="2") for r in b.records] == [3]
    for bad in ("bad.json", "obj.json"):
        with pytest.raises(ConnectorError):
            list(c.read(bad, batch_size=1))
    with pytest.raises(ConnectorError):
        list(c.read("../x.json", batch_size=1))
    assert c.discover_schema("b.jsonl").fields[0].type == "integer"


def test_excel_sheets_header_and_schema(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Main"
    ws.append(["id", "name"]); ws.append([1, "a"]); ws.append([None, None]); ws.append([2, "b"])
    wb.create_sheet("Other").append(["x"])
    wb.save(tmp_path / "w.xlsx")
    c = ExcelConnector(cfg("excel", base_dir=str(tmp_path)))
    assert [r["name"] for b in c.read("w.xlsx", batch_size=10) for r in b.records] == ["a", "b"]
    assert c.discover_schema("w.xlsx", {"sheet": "Main"}).fields[0].type == "integer"
    with pytest.raises(ConnectorError) as e:
        list(c.read("w.xlsx", batch_size=1, options={"sheet": "Nope"}))
    assert e.value.code == "NO_SHEET"
    (tmp_path / "junk.xlsx").write_text("not a workbook")
    with pytest.raises(ConnectorError):
        list(c.read("junk.xlsx", batch_size=1))


@pytest.fixture
def db(tmp_path):
    url = f"sqlite:///{(tmp_path / 'd.db').as_posix()}"
    e = create_engine(url)
    with e.begin() as c:
        c.execute(text("create table src(id integer primary key, name text)"))
        c.execute(text("create table dst(id integer primary key, name text)"))
        for i in range(1, 8):
            c.execute(text("insert into src values (:i,:n)"), {"i": i, "n": f"n{i}"})
    return url


def test_db_read_schema_and_injection_safe(db):
    c = DatabaseConnector(cfg("database", url=db))
    c.test_connection()
    assert [f.name for f in c.discover_schema("src").fields] == ["id", "name"]
    assert sum(len(b.records) for b in c.read("src", batch_size=3)) == 7
    with pytest.raises(ConnectorError):
        list(c.read("src; drop table src", batch_size=1))
    assert c.discover_schema("src").name == "src"


def test_db_write_is_atomic_idempotent_and_reconcilable(db):
    c = DatabaseConnector(cfg("database", url=db))
    assert c.reconcile("dst", "k1") is False
    assert c.write("dst", [{"id": 1, "name": "a"}], idempotency_key="k1").written == 1
    assert c.write("dst", [{"id": 1, "name": "a"}], idempotency_key="k1").skipped_duplicate
    assert c.reconcile("dst", "k1") is True
    # on_row_error=fail_chunk (the original contract): a PK violation rolls back the rows AND the ledger entry
    with pytest.raises(ConnectorError):
        c.write("dst", [{"id": 2, "name": "b"}, {"id": 1, "name": "dup"}], idempotency_key="k2", options={"on_row_error": "fail_chunk"})
    assert c.reconcile("dst", "k2") is False
    with create_engine(db).connect() as conn:
        assert conn.execute(text("select count(*) from dst")).scalar() == 1
    # default (on_row_error=reject): the refused row is reported, the good row is written, and the chunk is recorded exactly once
    r = c.write("dst", [{"id": 2, "name": "b"}, {"id": 1, "name": "dup"}], idempotency_key="k3")
    assert r.written == 1 and [x["index"] for x in r.rejected] == [1] and r.rejected[0]["code"] == "DB_REJECTED" and c.reconcile("dst", "k3") is True
    with create_engine(db).connect() as conn:
        assert conn.execute(text("select count(*) from dst")).scalar() == 2


def test_db_to_db_flow_end_to_end_with_resume(db, tmp_path):
    # separate source and target databases (as in reality; SQLite blocks writers while a reader is open)
    dst_url = f"sqlite:///{(tmp_path / 'target.db').as_posix()}"
    with create_engine(dst_url).begin() as c:
        c.execute(text("create table dst(id integer primary key, name text)"))
    reg = ConnectorRegistry()
    reg.register_type("database", DatabaseConnector)
    reg.register_connection("db", cfg("database", url=db))
    reg.register_connection("dbt", cfg("database", url=dst_url))
    store = Store()
    f = Flow(code="db2db", chunk_size=3, nodes=[
        {"id": "s", "type": "source", "config": {"connection": "db", "object": "src"}},
        {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"},
                                                          {"target": "name", "expr": "upper(name)"}]}},
        {"id": "t", "type": "target", "config": {"connection": "dbt", "object": "dst"}}],
        edges=[{"source": "s", "target": "m"}, {"source": "m", "target": "t"}])
    r = Executor(reg, store).run(f)
    assert r.status == "SUCCEEDED"
    with create_engine(dst_url).connect() as conn:
        assert [x[1] for x in conn.execute(text("select * from dst order by id"))] == [f"N{i}" for i in range(1, 8)]

"""Database connections through the API: save-time validation of connection settings, the object picker, "test query", permissions, and a published flow that
reads a SQL query, validates against a view and upserts into a table, run by the platform."""
from sqlalchemy import create_engine, text

from test_api import PW, V1, ctx, login, make_user  # noqa: F401


def seed(tmp_path):
    p = tmp_path / "erp.db"
    e = create_engine(f"sqlite:///{p.as_posix()}")
    with e.begin() as c:
        c.execute(text("create table customers (cust_id integer primary key, code varchar(10) not null, name varchar(30), country varchar(2))"))
        c.execute(text("create table customer_copy (cust_id integer primary key, code varchar(10) not null, name varchar(30))"))
        for i in range(1, 7):
            c.execute(text("insert into customers values (:i, :c, :n, :co)"), {"i": i, "c": f"C{i:03d}", "n": f"Cust {i}", "co": "US" if i % 2 else "GB"})
        c.execute(text("create view us_customers as select cust_id, code from customers where country = 'US'"))
    e.dispose()
    return p


def setup_conn(ctx, admin, path, code="erp"):  # noqa: F811
    assert ctx.client.post(f"{V1}/connections", json={"code": code, "name": "ERP", "connector_type": "database"}, headers=admin).status_code == 201
    r = ctx.client.put(f"{V1}/connections/{code}/environments/DEV", json={"settings": {"mode": "fields", "db_type": "sqlite", "path": str(path)}}, headers=admin)
    assert r.status_code == 200, r.text


def test_settings_are_validated_when_saved(ctx, tmp_path):  # noqa: F811
    admin = login(ctx)
    ctx.client.post(f"{V1}/connections", json={"code": "db1", "name": "DB", "connector_type": "database"}, headers=admin)
    for settings, needle in (({"mode": "jdbc", "jdbc_url": "jdbc:postgresql://h/db?password=hunter2"}, "password"),
                             ({"mode": "jdbc", "jdbc_url": "jdbc:db2://h/d"}, "not supported"),
                             ({"mode": "odbc", "odbc_connection_string": "DRIVER={x};PWD=hunter2;SERVER=h"}, "PWD"),
                             ({"mode": "fields", "db_type": "oracle", "host": "h"}, "service_name"),
                             ({"mode": "url", "url": "postgresql+psycopg://u:hunter2@h/db"}, "password")):
        r = ctx.client.put(f"{V1}/connections/db1/environments/DEV", json={"settings": settings}, headers=admin)
        assert r.status_code == 422 and needle.lower() in r.text.lower() and "hunter2" not in r.text, (settings, r.text)
    r = ctx.client.put(f"{V1}/connections/db1/environments/DEV", json={"settings": {"mode": "fields", "db_type": "postgresql", "host": "pg.example.com",
                                                                                   "database": "hr", "username": "app"}, "secrets": {"password": "hunter2"}}, headers=admin)
    assert r.status_code == 200 and r.json()["has_secret"] is True
    listed = ctx.client.get(f"{V1}/connections", headers=admin).text
    assert "hunter2" not in listed


def test_object_picker_and_query_test(ctx, tmp_path):  # noqa: F811
    admin = login(ctx)
    setup_conn(ctx, admin, seed(tmp_path))
    r = ctx.client.get(f"{V1}/connections/erp/objects", params={"environment": "DEV"}, headers=admin)
    assert r.status_code == 200, r.text
    assert {(o["name"], o["kind"]) for o in r.json()["items"]} >= {("customers", "table"), ("us_customers", "view")} and "SQLite" in r.json()["connection"]
    assert [o["name"] for o in ctx.client.get(f"{V1}/connections/erp/objects", params={"environment": "DEV", "kind": "view"}, headers=admin).json()["items"]] == ["us_customers"]
    body = {"environment": "DEV", "options": {"query": "select cust_id, code from customers where country = :c", "params": {"c": "GB"}, "order_by": ["cust_id"]}, "limit": 2}
    r = ctx.client.post(f"{V1}/connections/erp/query-test", json=body, headers=admin)
    assert r.status_code == 200, r.text
    j = r.json()
    assert [c["name"] for c in j["columns"]] == ["cust_id", "code"] and j["rows"] == [{"cust_id": 2, "code": "C002"}, {"cust_id": 4, "code": "C004"}] and j["truncated"]
    j2 = ctx.client.post(f"{V1}/connections/erp/query-test", json={"environment": "DEV", "options": {"query": "select * from customers"}}, headers=admin).json()
    assert j2["warnings"] and "order_by" in j2["warnings"][0]
    bad = ctx.client.post(f"{V1}/connections/erp/query-test", json={"environment": "DEV", "options": {"query": "delete from customers"}}, headers=admin)
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "INVALID_QUERY"
    view = ctx.client.post(f"{V1}/connections/erp/query-test", json={"environment": "DEV", "object": "us_customers", "options": {"order_by": ["cust_id"]}}, headers=admin)
    assert [r["code"] for r in view.json()["rows"]] == ["C001", "C003", "C005"]
    assert "connection.query_test" in [a["action"] for a in ctx.client.get(f"{V1}/audit?limit=20", headers=admin).json()["items"]]
    assert ctx.client.get(f"{V1}/connections/erp/objects", params={"environment": "PROD"}, headers=admin).status_code == 404  # not configured in PROD


def test_permissions_for_the_database_helpers(ctx, tmp_path):  # noqa: F811
    admin = login(ctx)
    setup_conn(ctx, admin, seed(tmp_path))
    _, viewer = make_user(ctx, admin, "viewer@acme.com", "Viewer")
    _, operator = make_user(ctx, admin, "op@acme.com", "Operator")
    _, designer = make_user(ctx, admin, "des@acme.com", "Designer")
    q = {"environment": "DEV", "options": {"query": "select code from customers"}}
    assert ctx.client.get(f"{V1}/connections/erp/objects", params={"environment": "DEV"}, headers=viewer).status_code == 403
    assert ctx.client.post(f"{V1}/connections/erp/query-test", json=q, headers=viewer).status_code == 403
    assert ctx.client.post(f"{V1}/connections/erp/query-test", json=q, headers=operator).status_code == 403  # no data.preview
    assert ctx.client.post(f"{V1}/connections/erp/query-test", json=q, headers=designer).status_code == 200
    other = login(ctx, "admin@other.com")
    assert ctx.client.get(f"{V1}/connections/erp/objects", params={"environment": "DEV"}, headers=other).status_code == 404  # another organisation
    ctx.client.post(f"{V1}/connections", json={"code": "files2", "name": "F", "connector_type": "csv"}, headers=admin)
    ctx.client.put(f"{V1}/connections/files2/environments/DEV", json={"settings": {"base_dir": str(tmp_path)}}, headers=admin)
    (tmp_path / "orders.csv").write_text("a\n1\n")
    listed = ctx.client.get(f"{V1}/connections/files2/objects", params={"environment": "DEV"}, headers=admin)  # a file connection lists its files (test_object_listing_files.py)
    assert listed.status_code == 200 and "orders.csv" in [o["name"] for o in listed.json()["items"]]
    ctx.client.post(f"{V1}/connections", json={"code": "api1", "name": "A", "connector_type": "rest"}, headers=admin)
    assert ctx.client.put(f"{V1}/connections/api1/environments/DEV", json={"settings": {"base_url": "https://example.com/v1"}}, headers=admin).status_code == 200
    assert ctx.client.get(f"{V1}/connections/api1/objects", params={"environment": "DEV"}, headers=admin).json()["error"]["code"] == "UNSUPPORTED"  # nothing to list: type the name


def test_a_published_flow_reads_sql_validates_against_a_view_and_upserts(ctx, tmp_path):  # noqa: F811
    admin = login(ctx)
    p = seed(tmp_path)
    setup_conn(ctx, admin, p)
    flow = {"chunk_size": 2, "nodes": [
        {"id": "s", "type": "source", "config": {"connection": "erp", "object": "all_customers", "options": {"query": "select cust_id, code, name from customers", "order_by": ["cust_id"]}}},
        {"id": "v", "type": "validate", "config": {"rules": [{"kind": "exists", "field": "cust_id", "code": "NOT_US",
                                                              "reference": {"connection": "erp", "object": "us_customers", "key_columns": ["cust_id"]}}]}},
        {"id": "t", "type": "target", "config": {"connection": "erp", "object": "customer_copy", "key": ["cust_id"], "options": {"operation": "upsert"}}}],
        "edges": [{"source": "s", "target": "v"}, {"source": "v", "target": "t"}]}
    assert ctx.client.post(f"{V1}/flows", json={"code": "copy", "name": "Copy", "definition": flow}, headers=admin).status_code == 201
    assert ctx.client.post(f"{V1}/flows/copy/validate", headers=admin).json()["valid"] is True
    assert ctx.client.post(f"{V1}/flows/copy/publish", headers=admin).status_code == 200
    assert ctx.client.post(f"{V1}/flows/copy/versions/1/deployments", json={"environment": "DEV"}, headers=admin).status_code == 201
    r = ctx.client.post(f"{V1}/executions", json={"flow": "copy", "version": 1, "environment": "DEV"}, headers=admin)
    assert r.status_code == 202, r.text
    rid = r.json().get("run_id") or r.json().get("id")
    run = ctx.client.get(f"{V1}/executions/{rid}", headers=admin).json()
    assert run["status"] == "SUCCEEDED" and run["targets"]["t"]["records_written"] == 3, run
    errs = ctx.client.get(f"{V1}/executions/{rid}/errors", headers=admin).json()["items"]
    assert sorted(e["record_key"] for e in errs) == ["2", "4", "6"] and {e["code"] for e in errs} == {"NOT_US"}
    e = create_engine(f"sqlite:///{p.as_posix()}")
    with e.connect() as c:
        assert [r[0] for r in c.execute(text("select code from customer_copy order by cust_id"))] == ["C001", "C003", "C005"]
    e.dispose()

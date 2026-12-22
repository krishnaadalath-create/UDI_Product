"""The designer's "File / table" drop-down for file connections: list_objects of the CSV / JSON / Excel / XML connectors, and the API endpoint that serves it."""
import json

import pytest

from udi.connectors.csv_connector import CsvConnector
from udi.connectors.excel_connector import ExcelConnector
from udi.connectors.files_common import MAX_LIST_DEPTH, list_files
from udi.connectors.json_connector import JsonConnector
from udi.connectors.xml_connector import XmlConnector
from udi.sdk import ConnectionConfig, ConnectorError

from test_api import V1, ctx, login  # noqa: F401


@pytest.fixture
def folder(tmp_path):
    for name in ("orders.csv", "Customers.CSV", "prices.tsv", "notes.txt", "a.json", "b.jsonl", "c.ndjson", "book.xlsx", "doc.xml", "readme.md", "image.png",
                 ".hidden.csv", "sub/deep.csv", "sub/inner/deeper.csv", "sub/.git/skip.csv", "orders.csv.udi-ledger"):
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    (tmp_path / "chain" / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "chain" / "a" / "b" / "c" / "too_deep.csv").write_text("x")
    return tmp_path


def conn(cls, type_, folder):
    return cls(ConnectionConfig(connector_type=type_, settings={"base_dir": str(folder)}))


def names(items):
    return [i["name"] for i in items]


def test_each_file_connector_lists_only_its_own_kinds_of_file(folder):
    assert names(conn(CsvConnector, "csv", folder).list_objects()) == ["Customers.CSV", "notes.txt", "orders.csv", "prices.tsv", "sub/deep.csv", "sub/inner/deeper.csv"]
    assert names(conn(JsonConnector, "json", folder).list_objects()) == ["a.json", "b.jsonl", "c.ndjson"]
    assert names(conn(ExcelConnector, "excel", folder).list_objects()) == ["book.xlsx"]
    assert names(conn(XmlConnector, "xml", folder).list_objects()) == ["doc.xml"]


def test_listing_skips_hidden_files_ledgers_and_anything_too_deep_and_shapes_rows_like_database_objects(folder):
    got = conn(CsvConnector, "csv", folder).list_objects()
    assert not any(n.startswith(".") or "/." in n or n.endswith(".udi-ledger") or "too_deep" in n for n in names(got))
    assert MAX_LIST_DEPTH == 3 and all(set(i) == {"name", "schema", "kind"} and i["kind"] == "file" and i["schema"] is None for i in got)


def test_search_limit_and_kind(folder):
    c = conn(CsvConnector, "csv", folder)
    assert names(c.list_objects(search="ORD")) == ["orders.csv"]  # any case
    assert names(c.list_objects(search="deep")) == ["sub/deep.csv", "sub/inner/deeper.csv"]
    assert len(c.list_objects(limit=2)) == 2
    assert c.list_objects(kind="table") == [] and c.list_objects(kind="view") == []  # a file connection has neither
    assert len(c.list_objects(kind="file")) == 6


def test_a_missing_folder_is_a_clear_error(tmp_path):
    with pytest.raises(ConnectorError) as e:
        list_files(tmp_path / "nope", (".csv",), None, "", 10)
    assert e.value.code == "NOT_FOUND"


def test_the_objects_endpoint_serves_files_and_rejects_connections_that_cannot_list(ctx, folder):  # noqa: F811
    admin = login(ctx)
    for code, ctype in (("files", "csv"), ("hooks", "rest")):
        assert ctx.client.post(f"{V1}/connections", json={"code": code, "name": code, "connector_type": ctype}, headers=admin).status_code == 201
    r = ctx.client.put(f"{V1}/connections/files/environments/DEV", json={"settings": {"base_dir": str(folder)}}, headers=admin)
    assert r.status_code == 200, r.text
    got = ctx.client.get(f"{V1}/connections/files/objects", params={"environment": "DEV"}, headers=admin)
    assert got.status_code == 200 and "orders.csv" in names(got.json()["items"])
    assert names(ctx.client.get(f"{V1}/connections/files/objects", params={"environment": "DEV", "search": "price"}, headers=admin).json()["items"]) == ["prices.tsv"]
    r = ctx.client.put(f"{V1}/connections/hooks/environments/DEV", json={"settings": {"base_url": "https://example.com/v1"}}, headers=admin)
    assert r.status_code == 200, r.text
    no = ctx.client.get(f"{V1}/connections/hooks/objects", params={"environment": "DEV"}, headers=admin)  # a REST connection has no list of objects: the designer falls back to typing
    assert no.status_code == 422 and no.json()["error"]["code"] == "UNSUPPORTED"
    q = ctx.client.post(f"{V1}/connections/files/query-test", json={"environment": "DEV", "object": "orders.csv", "options": {}}, headers=admin)
    assert q.status_code == 422 and "not a database connection" in json.dumps(q.json())

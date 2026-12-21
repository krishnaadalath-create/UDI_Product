"""XML connector: streaming read, atomic idempotent write, hostile input, and real flows through the API."""
import csv
import os
import time
from datetime import date, datetime
from decimal import Decimal

import pytest
from defusedxml.ElementTree import parse as safe_parse

from test_api import V1, ctx, login  # noqa: F401
from udi.agent.policy import AgentPolicy, PolicyDenied
from udi.connectors.xml_connector import STALE_PART_HOURS, XmlConnector, build_record, xml_name
from udi.platform.registry import CONNECTOR_TYPES
from udi.sdk import ConnectionConfig, ConnectorError

STAFF = ('<?xml version="1.0"?><staff>'
         '<person id="1"><name>Ann</name><address type="home"><city>Oslo</city></address><phone>1</phone><phone>2</phone></person>'
         '<person id="2"><name>Bob</name><salary/></person>'
         '<person id="3"><name>Cy &amp; Co</name><salary>4100.5</salary></person><meta>x</meta></staff>')


def conn(tmp_path):
    return XmlConnector(ConnectionConfig(connector_type="xml", settings={"base_dir": str(tmp_path)}))


def put(tmp_path, name, text):
    (tmp_path / name).write_text(text, encoding="utf-8")


def rows(c, name, **kw):
    return [r for b in c.read(name, batch_size=kw.pop("batch_size", 100), **kw) for r in b.records]


# ---------------------------------------------------------------- registration and configuration
def test_the_connector_is_registered_and_declares_what_it_can_do(tmp_path):
    assert CONNECTOR_TYPES["xml"] is XmlConnector
    cap = XmlConnector.capabilities()
    assert (cap.can_read, cap.can_write, cap.schema_discovery, cap.idempotency, cap.secure_agent_compatible) == (True, True, True, True, True)
    assert conn(tmp_path).validate_config(ConnectionConfig(connector_type="xml", settings={})) == ["base_dir is required"]
    conn(tmp_path).test_connection()
    with pytest.raises(ConnectorError, match="not found"):
        XmlConnector(ConnectionConfig(connector_type="xml", settings={"base_dir": str(tmp_path / "nope")})).test_connection()


def test_paths_cannot_escape_the_base_directory(tmp_path):
    base = tmp_path / "base"; base.mkdir()
    (tmp_path / "secret.xml").write_text("<r><x><a>1</a></x><x><a>2</a></x></r>")
    c = XmlConnector(ConnectionConfig(connector_type="xml", settings={"base_dir": str(base)}))
    for bad in ("../secret.xml", "..\\secret.xml", str(tmp_path / "secret.xml")):
        with pytest.raises(ConnectorError) as e:
            rows(c, bad)
        assert e.value.code in ("FORBIDDEN", "NOT_FOUND")
    with pytest.raises(ConnectorError):
        c.write("../out.xml", [{"a": 1}], idempotency_key="r:t:0")
    assert not (tmp_path / "out.xml").exists()


# ---------------------------------------------------------------- reading
def test_records_attributes_nesting_repeats_and_empty_elements(tmp_path):
    put(tmp_path, "s.xml", STAFF)
    c = conn(tmp_path)
    got = rows(c, "s.xml")
    assert [r["@id"] for r in got] == ["1", "2", "3"] and got[0]["address.city"] == "Oslo" and got[0]["address.@type"] == "home"
    assert (got[0]["phone"], got[0]["phone[2]"]) == ("1", "2") and got[2]["name"] == "Cy & Co"
    assert got[1]["salary"] is None and got[0]["salary"] is None  # an empty element, and a missing one, are both an empty value
    assert all(set(r) == set(got[0]) for r in got)  # complete rows: every column the sample knows is present
    sch = c.discover_schema("s.xml")
    assert [(f.name, f.type) for f in sch.fields if f.name in ("@id", "salary", "name")] == [("@id", "integer"), ("name", "string"), ("salary", "number")]


def test_an_explicit_record_element_and_namespaces(tmp_path):
    put(tmp_path, "m.xml", '<r xmlns="urn:x"><meta><v>1</v></meta><meta><v>2</v></meta><item><id>7</id></item></r>')
    c = conn(tmp_path)
    assert [r["v"] for r in rows(c, "m.xml")] == ["1", "2"]  # auto: the most frequent child element
    assert rows(c, "m.xml", options={"record": "item"}) == [{"id": "7"}]  # explicit; the namespace is ignored in names


def test_reads_resume_from_a_cursor_without_gaps_or_repeats(tmp_path):
    put(tmp_path, "n.xml", "<r>" + "".join(f"<p><id>{i}</id></p>" for i in range(1, 8)) + "</r>")
    c = conn(tmp_path)
    first = c.read("n.xml", batch_size=3)
    b1 = next(first)
    first.close()
    assert [r["id"] for r in b1.records] == ["1", "2", "3"] and b1.next_cursor == "3"
    rest = rows(c, "n.xml", batch_size=3, cursor=b1.next_cursor)
    assert [r["id"] for r in rest] == ["4", "5", "6", "7"]


def test_a_large_document_streams(tmp_path):
    p = tmp_path / "big.xml"
    with open(p, "w", encoding="utf-8") as f:
        f.write("<r>")
        for i in range(60000):
            f.write(f"<p><id>{i}</id><name>name-{i}</name></p>")
        f.write("</r>")
    c = conn(tmp_path)
    t0 = time.time()
    n = sum(len(b.records) for b in c.read("big.xml", batch_size=5000))
    assert n == 60000 and time.time() - t0 < 60


def test_hostile_or_broken_documents_are_refused_with_a_reason(tmp_path):
    put(tmp_path, "bomb.xml", '<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><r><x>&b;</x><x>y</x></r>')
    put(tmp_path, "xxe.xml", '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY f SYSTEM "file:///etc/passwd">]><r><x>&f;</x><x>y</x></r>')
    put(tmp_path, "cut.xml", "<r><x>1</x><x>")
    put(tmp_path, "empty.xml", "<r></r>")
    c = conn(tmp_path)
    for name, code in (("bomb.xml", "FORBIDDEN_XML"), ("xxe.xml", "FORBIDDEN_XML"), ("cut.xml", "BAD_XML"), ("empty.xml", "NO_RECORDS")):
        with pytest.raises(ConnectorError) as e:
            rows(c, name)
        assert e.value.code == code, name
    with pytest.raises(ConnectorError) as e:
        rows(c, "missing.xml")
    assert e.value.code == "NOT_FOUND"


# ---------------------------------------------------------------- writing
def write_all(c, name, chunks, run="r1", **opts):
    o = {"run_id": run, "target_id": "t", **opts}
    c.prepare_write(name)
    for i, ch in enumerate(chunks):
        c.write(name, ch, idempotency_key=f"{run}:t:{i}", options=o)
    c.finalize_write(name, options=o)


def test_chunks_are_assembled_in_order_into_one_well_formed_document(tmp_path):
    c = conn(tmp_path)
    write_all(c, "o.xml", [[{"id": i, "name": f"n{i}"}] for i in range(12)], root="people", record="person", columns=["id", "name"])
    doc = safe_parse(str(tmp_path / "o.xml")).getroot()
    assert doc.tag == "people" and [p.find("id").text for p in doc] == [str(i) for i in range(12)]  # chunk 10 sorts after chunk 9: numeric order
    assert (tmp_path / "o.xml").read_text(encoding="utf-8").startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert not list(tmp_path.glob("*.tmp")) and not (tmp_path / "o.xml.udi-parts").exists()  # no scratch left behind


def test_a_retried_chunk_is_never_written_twice_and_reconcile_tells_the_truth(tmp_path):
    c = conn(tmp_path)
    o = {"run_id": "r1", "target_id": "t", "root": "r", "record": "p", "columns": ["id"]}
    c.prepare_write("o.xml")
    assert c.reconcile("o.xml", "r1:t:0") is False
    assert c.write("o.xml", [{"id": 1}], idempotency_key="r1:t:0", options=o).written == 1
    assert c.reconcile("o.xml", "r1:t:0") is True
    again = c.write("o.xml", [{"id": 1}], idempotency_key="r1:t:0", options=o)
    assert again.written == 0 and again.skipped_duplicate is True
    c.finalize_write("o.xml", options=o)
    assert len(safe_parse(str(tmp_path / "o.xml")).getroot()) == 1


def test_a_crash_before_the_end_never_leaves_a_half_written_document_and_the_run_resumes(tmp_path):
    c = conn(tmp_path)
    o = {"run_id": "r1", "target_id": "t", "root": "r", "record": "p", "columns": ["id"]}
    c.prepare_write("o.xml")
    c.write("o.xml", [{"id": 1}], idempotency_key="r1:t:0", options=o)
    c.write("o.xml", [{"id": 2}], idempotency_key="r1:t:1", options=o)
    assert not (tmp_path / "o.xml").exists()  # nothing is visible until the run is complete: no unclosed document, ever
    c2 = conn(tmp_path)  # a new process resumes the same run
    c2.prepare_write("o.xml")
    assert c2.write("o.xml", [{"id": 2}], idempotency_key="r1:t:1", options=o).skipped_duplicate is True
    c2.write("o.xml", [{"id": 3}], idempotency_key="r1:t:2", options=o)
    c2.finalize_write("o.xml", options=o)
    c2.finalize_write("o.xml", options=o)  # finalising twice (a resumed run) is a no-op
    assert [p.find("id").text for p in safe_parse(str(tmp_path / "o.xml")).getroot()] == ["1", "2", "3"]


def test_a_new_run_replaces_the_file_even_when_it_writes_nothing_and_append_adds(tmp_path):
    c = conn(tmp_path)
    write_all(c, "o.xml", [[{"id": 1}, {"id": 2}]], run="r1", root="r", record="p", columns=["id"])
    write_all(c, "o.xml", [], run="r2", root="r", record="p", columns=["id"])  # an empty source: overwrite means the file is now empty
    assert len(safe_parse(str(tmp_path / "o.xml")).getroot()) == 0
    write_all(c, "o.xml", [[{"id": 5}]], run="r3", root="r", record="p", columns=["id"])
    write_all(c, "o.xml", [[{"id": 6}]], run="r4", root="r", record="p", columns=["id"], mode="append")
    assert [p.find("id").text for p in safe_parse(str(tmp_path / "o.xml")).getroot()] == ["5", "6"]
    (tmp_path / "bad.xml").write_text("<r><p>")
    with pytest.raises(ConnectorError) as e:
        write_all(c, "bad.xml", [[{"id": 1}]], run="r5", root="r", record="p", columns=["id"], mode="append")
    assert e.value.code == "BAD_XML"


def test_values_are_escaped_typed_and_invalid_characters_are_visible(tmp_path):
    c = conn(tmp_path)
    rec = {"t": "a <b> & \"c\"", "when": datetime(2026, 1, 2, 3, 4), "day": date(2026, 1, 2), "amt": Decimal("12.50"), "ok": True, "nul": None, "ctl": "x\x00y\x0bz", "n": 5, "f": 1.5}
    write_all(c, "v.xml", [[rec]], root="r", record="p", columns=list(rec))
    root = safe_parse(str(tmp_path / "v.xml")).getroot()  # still parses: nothing broke the markup
    p = root[0]
    assert p.find("t").text == 'a <b> & "c"' and p.find("when").text == "2026-01-02T03:04:00" and p.find("day").text == "2026-01-02"
    assert p.find("amt").text == "12.50" and p.find("ok").text == "true" and p.find("nul").text is None and (p.find("n").text, p.find("f").text) == ("5", "1.5")
    assert p.find("ctl").text == "x\ufffdy\ufffdz"  # replaced with U+FFFD, not silently dropped


def test_names_are_made_valid_and_structure_round_trips(tmp_path):
    assert [xml_name(x) for x in ("first name", "1st", "a<b>", "ok-name.v2", "")] == ["first_name", "_1st", "a_b_", "ok-name.v2", "_"]
    cols = ["@id", "name", "address.city", "address.@type", "phone", "phone[2]", "salary"]
    rec = {"@id": "9", "name": "Ann", "address.city": "Oslo", "address.@type": "home", "phone": "1", "phone[2]": "2", "salary": None}
    c = conn(tmp_path)
    write_all(c, "rt.xml", [[rec, {**rec, "@id": "10", "name": "Bob"}]], root="staff", record="person", columns=cols)
    back = rows(c, "rt.xml")
    assert [{k: v for k, v in r.items() if k in cols} for r in back] == [rec, {**rec, "@id": "10", "name": "Bob"}]  # write -> read reproduces the records
    tree = safe_parse(str(tmp_path / "rt.xml")).getroot()
    assert tree[0].get("id") == "9" and tree[0].find("address").get("type") == "home" and [p.text for p in tree[0].findall("phone")] == ["1", "2"]
    assert build_record("p", {"a": 1}, ["a"]).tag == "p"


def test_stale_parts_of_crashed_runs_are_cleaned_up_but_a_live_run_is_not_touched(tmp_path):
    c = conn(tmp_path)
    o = {"run_id": "live", "target_id": "t", "root": "r", "record": "p", "columns": ["id"]}
    c.prepare_write("o.xml")
    c.write("o.xml", [{"id": 1}], idempotency_key="live:t:0", options=o)
    c.write("o.xml", [{"id": 1}], idempotency_key="dead:t:0", options={**o, "run_id": "dead"})
    root = tmp_path / "o.xml.udi-parts"
    dirs = {d.name: d for d in root.iterdir()}
    assert len(dirs) == 2
    old = time.time() - (STALE_PART_HOURS + 1) * 3600
    victim = [d for d in dirs.values() if any(f.read_text(encoding="utf-8") for f in d.glob("*.part"))][1]
    os.utime(victim, (old, old))
    c.prepare_write("o.xml")
    assert len(list(root.iterdir())) == 1


# ---------------------------------------------------------------- the same parser as uploads, and agent policy
def test_the_connector_and_the_upload_detector_agree_about_a_document(tmp_path):
    from udi.files import detect as D
    put(tmp_path, "s.xml", STAFF)
    det = D.detect_xml(str(tmp_path / "s.xml"))
    assert [f.name for f in conn(tmp_path).discover_schema("s.xml").fields] == [c["name"] for c in det.columns]


def test_agents_confine_xml_to_their_allowed_directories(tmp_path):
    ok, outside = tmp_path / "ok", tmp_path / "outside"
    ok.mkdir(); outside.mkdir()
    pol = AgentPolicy.from_config({"allowed_types": ["xml"], "allowed_dirs": [str(ok)]})
    pol.check("xml", {"base_dir": str(ok)})
    for bad in (str(outside), str(ok / ".." / "outside")):
        with pytest.raises(PolicyDenied):
            pol.check("xml", {"base_dir": bad})


# ---------------------------------------------------------------- inside real flows
def make_conns(ctx, admin):  # noqa: F811
    c = ctx.client
    for code, kind in (("xmlc", "xml"), ("csvc", "csv")):
        assert c.post(f"{V1}/connections", json={"code": code, "name": code, "connector_type": kind}, headers=admin).status_code == 201
        assert c.put(f"{V1}/connections/{code}/environments/DEV", json={"settings": {"base_dir": str(ctx.dev)}}, headers=admin).status_code == 200


def run_flow(ctx, admin, code, src, tgt, mappings, src_opts=None, tgt_opts=None):  # noqa: F811
    flow = {"chunk_size": 2, "nodes": [{"id": "s", "type": "source", "config": {"connection": src[0], "object": src[1], **({"options": src_opts} if src_opts else {})}},
                                       {"id": "m", "type": "map", "config": {"mappings": mappings}},
                                       {"id": "t", "type": "target", "config": {"connection": tgt[0], "object": tgt[1], **({"options": tgt_opts} if tgt_opts else {})}}],
            "edges": [{"source": "s", "target": "m"}, {"source": "m", "target": "t"}]}
    c = ctx.client
    assert c.post(f"{V1}/flows", json={"code": code, "name": code, "definition": flow}, headers=admin).status_code == 201
    assert c.post(f"{V1}/flows/{code}/publish", headers=admin).status_code == 200
    assert c.post(f"{V1}/flows/{code}/versions/1/deployments", json={"environment": "DEV"}, headers=admin).status_code == 201
    return c.post(f"{V1}/executions", json={"flow": code, "version": 1, "environment": "DEV"}, headers=admin).json()


def test_csv_to_xml_and_xml_to_csv_through_the_real_engine(ctx):  # noqa: F811
    admin = login(ctx)
    make_conns(ctx, admin)
    with open(ctx.dev / "in.csv", "w", newline="") as f:
        csv.writer(f).writerows([["id", "name", "note"], ["1", "Ann", "a & b"], ["2", "Bob", ""], ["3", "Cy", "<x>"], ["4", "Dee", "ü"], ["5", "Eve", "z"]])
    r = run_flow(ctx, admin, "to_xml", ("csvc", "in.csv"), ("xmlc", "out.xml"), [{"target": "@id", "source": "id"}, {"target": "name", "source": "name"}, {"target": "note", "source": "note"}],
                 tgt_opts={"root": "people", "record": "person"})
    assert r["status"] == "SUCCEEDED" and r["targets"]["t"]["records_written"] == 5
    people = safe_parse(str(ctx.dev / "out.xml")).getroot()
    assert people.tag == "people" and [(p.get("id"), p.find("name").text, p.find("note").text) for p in people] == [("1", "Ann", "a & b"), ("2", "Bob", None), ("3", "Cy", "<x>"), ("4", "Dee", "ü"), ("5", "Eve", "z")]
    back = run_flow(ctx, admin, "to_csv", ("xmlc", "out.xml"), ("csvc", "back.csv"), [{"target": "id", "source": "@id"}, {"target": "who", "expr": "upper(name)"}, {"target": "note", "source": "note"}])
    assert back["status"] == "SUCCEEDED" and back["targets"]["t"]["records_written"] == 5
    with open(ctx.dev / "back.csv", newline="", encoding="utf-8") as f:
        assert [(r["id"], r["who"], r["note"]) for r in csv.DictReader(f)] == [("1", "ANN", "a & b"), ("2", "BOB", ""), ("3", "CY", "<x>"), ("4", "DEE", "ü"), ("5", "EVE", "z")]
    sch = ctx.client.post(f"{V1}/connections/xmlc/discover", json={"environment": "DEV", "object": "out.xml"}, headers=admin).json()
    assert [f["name"] for f in sch["fields"]] == ["@id", "name", "note"]


def test_xml_files_are_read_over_sftp_with_the_same_parser(tmp_path):
    from test_sftp import put as sput, rows as srows, sftp
    from sftp_fake import FakeSftp
    (tmp_path / "in").mkdir(); (tmp_path / "out").mkdir()
    server = FakeSftp(tmp_path)
    server.conns = []
    from udi.sdk.egress import EgressPolicy, set_policy_for_tests
    set_policy_for_tests(EgressPolicy(allow_loopback=True))
    try:
        sput(server, "in/staff.xml", STAFF)
        sput(server, "in/bomb.xml", '<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaa"><!ENTITY b "&a;&a;">]><r><x>&b;</x><x>y</x></r>')
        c = sftp(server)
        got = srows(c, "staff.xml")
        assert [r["@id"] for r in got] == ["1", "2", "3"] and got[0]["address.city"] == "Oslo" and got[1]["salary"] is None
        assert len(srows(c, "staff.xml", record="person")) == 3  # an explicit record element works over SFTP too
        assert {r["_source_file"] for r in srows(c, "staff.xml", add_filename_column=True)} == {"staff.xml"}
        with pytest.raises(ConnectorError) as e:
            srows(c, "bomb.xml")
        assert e.value.code == "FORBIDDEN_XML"
    finally:
        for x in server.conns:
            x.close()
        server.close()
        set_policy_for_tests(None)

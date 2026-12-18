import csv
import io
import json
import os

import pytest
from openpyxl import Workbook

import paramiko
from sftp_fake import FakeSftp, pem
from udi.connectors.sftp_connector import SftpConnector, fingerprint
from udi.engine.executor import Executor
from udi.engine.graph import Flow
from udi.engine.store import Store
from udi.sdk import ConnectionConfig, ConnectorError, ConnectorRegistry
from udi.sdk.egress import EgressPolicy, set_policy_for_tests


@pytest.fixture(autouse=True)
def dev_policy():
    set_policy_for_tests(EgressPolicy(allow_loopback=True))
    yield
    set_policy_for_tests(None)


@pytest.fixture
def fs(tmp_path):
    (tmp_path / "in").mkdir(); (tmp_path / "out").mkdir()
    f = FakeSftp(tmp_path)
    made = []
    f.conns = made
    yield f
    for c in made:
        c.close()
    f.close()


def sftp(fs, base="/in", **over):
    s = {"host": "127.0.0.1", "port": fs.port, "username": "svc", "password": "pw-123", "base_dir": base, "host_key_sha256": fs.fingerprint, "timeout_seconds": 10}
    s.update(over)
    s = {k: v for k, v in s.items() if v is not None}
    c = SftpConnector(ConnectionConfig(connector_type="sftp", settings=s))
    fs.conns.append(c)
    return c


def put(fs, rel, text, mode="w", **kw):
    p = os.path.join(fs.root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, mode, **kw) as f:
        f.write(text)


def getf(fs, rel):
    with open(os.path.join(fs.root, rel), newline="") as f:
        return f.read()


def rows(c, obj, **opts):
    return [r for b in c.read(obj, batch_size=1000, options=opts) for r in b.records]


# ------------------------------------------------------------------ trust: host key pinning, auth, egress
def test_pinned_host_key_by_fingerprint_or_key_line_and_mismatch_is_refused_before_auth(fs):
    put(fs, "in/a.csv", "id\n1\n")
    assert rows(sftp(fs), "a.csv") == [{"id": "1"}]
    assert rows(sftp(fs, host_key_sha256=None, host_key=fs.host_key_line), "a.csv") == [{"id": "1"}]
    fs.auth_attempts.clear()
    other = paramiko.ECDSAKey.generate(bits=256)
    c = sftp(fs, host_key_sha256=fingerprint(other))
    with pytest.raises(ConnectorError) as e:
        rows(c, "a.csv")
    assert e.value.code == "HOST_KEY_MISMATCH" and not e.value.retryable and fs.fingerprint in str(e.value)
    assert fs.auth_attempts == []  # the password was never sent to an unverified server
    with pytest.raises(ConnectorError) as e2:
        rows(sftp(fs, host_key_sha256=None, host_key="ssh-rsa AAAAB3Nza"), "a.csv")
    assert e2.value.code == "HOST_KEY_MISMATCH"


def test_a_pinned_host_key_is_mandatory(fs):
    v = lambda **o: SftpConnector(ConnectionConfig(connector_type="sftp", settings={})).validate_config(ConnectionConfig(connector_type="sftp", settings={  # noqa: E731
        "host": "h", "username": "u", "password": "p", **o}))
    assert any("pinned host key" in p for p in v()) and v(host_key_sha256="SHA256:abc") == []
    assert any("SHA256:" in p for p in v(host_key_sha256="aa:bb:cc")) and any("password or a private_key" in p for p in
                                                                         SftpConnector(ConnectionConfig(connector_type="sftp", settings={})).validate_config(
                                                                             ConnectionConfig(connector_type="sftp", settings={"host": "h", "username": "u", "host_key_sha256": "SHA256:x"})))
    c = SftpConnector(ConnectionConfig(connector_type="sftp", settings={"host": "127.0.0.1", "port": fs.port, "username": "svc", "password": "pw-123"}))
    with pytest.raises(ConnectorError, match="pinned host key"):
        c.test_connection()  # even if validate_config is skipped, an unpinned connection is impossible
    assert fs.auth_attempts == []


def test_password_and_key_authentication_and_failures_do_not_leak_secrets(fs):
    put(fs, "in/a.csv", "id\n1\n")
    with pytest.raises(ConnectorError) as e:
        rows(sftp(fs, password="WRONG-PW-xyz"), "a.csv")
    assert e.value.code == "AUTH_FAILED" and not e.value.retryable and "WRONG-PW-xyz" not in str(e.value)
    key = paramiko.ECDSAKey.generate(bits=256)
    fs.authorized_keys["svc"] = [key]
    assert rows(sftp(fs, password=None, private_key=pem(key)), "a.csv") == [{"id": "1"}]
    with pytest.raises(ConnectorError) as e2:  # a valid-looking key that the server does not know
        rows(sftp(fs, password=None, private_key=pem(paramiko.ECDSAKey.generate(bits=256))), "a.csv")
    assert e2.value.code == "AUTH_FAILED"
    with pytest.raises(ConnectorError, match="could not be read"):
        rows(sftp(fs, password=None, private_key="-----BEGIN NONSENSE-----"), "a.csv")
    enc = io.StringIO(); key.write_private_key(enc, password="open-sesame")
    fs.authorized_keys["svc"] = [key]
    assert rows(sftp(fs, password=None, private_key=enc.getvalue(), passphrase="open-sesame"), "a.csv")
    with pytest.raises(ConnectorError, match="passphrase is required"):
        rows(sftp(fs, password=None, private_key=enc.getvalue()), "a.csv")


def test_egress_policy_blocks_the_connection_itself(fs):
    set_policy_for_tests(EgressPolicy())  # production defaults: loopback not allowed
    with pytest.raises(ConnectorError) as e:
        sftp(fs).test_connection()
    assert e.value.code == "EGRESS_DENIED" and fs.auth_attempts == []
    set_policy_for_tests(EgressPolicy(allow_loopback=True, allowed_hosts=("sftp.corp",)))
    with pytest.raises(ConnectorError, match="allowlist"):
        sftp(fs).test_connection()


def test_unreachable_server_is_retryable_and_test_connection_checks_base_dir(fs):
    with pytest.raises(ConnectorError) as e:
        SftpConnector(ConnectionConfig(connector_type="sftp", settings={"host": "127.0.0.1", "port": 9, "username": "u", "password": "p",
                                                                      "host_key_sha256": "SHA256:x", "timeout_seconds": 2})).test_connection()
    assert e.value.code == "NETWORK" and e.value.retryable
    sftp(fs).test_connection()
    with pytest.raises(ConnectorError) as e2:
        sftp(fs, base="/nope").test_connection()
    assert e2.value.code == "NOT_FOUND"


# ------------------------------------------------------------------ read
def test_formats_csv_tsv_jsonl_json_xlsx_and_options(fs):
    put(fs, "in/a.csv", "id;name\n1;Zoë\n2;Bob\n", "wb" if False else "w", encoding="latin-1")
    put(fs, "in/a.tsv", "id\tname\n1\tx\n")
    put(fs, "in/a.jsonl", '{"id":1,"a":{"b":2}}\n\n{"id":2}\n')
    put(fs, "in/a.json", json.dumps([{"id": 1, "t": [1]}]))
    wb = Workbook(); ws = wb.active; ws.append(["id", "n"]); ws.append([1, "x"]); ws.append([2, "y"]); wb.save(os.path.join(fs.root, "in/a.xlsx"))
    c = sftp(fs)
    assert rows(c, "a.csv", delimiter=";", encoding="latin-1")[0] == {"id": "1", "name": "Zoë"}
    assert rows(c, "a.tsv") == [{"id": "1", "name": "x"}]
    assert rows(c, "a.jsonl") == [{"id": 1, "a_b": 2}, {"id": 2}]
    assert rows(c, "a.json") == [{"id": 1, "t": "[1]"}]
    assert [r["n"] for r in rows(c, "a.xlsx")] == ["x", "y"]
    put(fs, "in/noext", "x")
    with pytest.raises(ConnectorError, match="options.format"):
        rows(c, "noext")
    assert rows(c, "noext", format="csv") == []


def test_glob_reads_files_in_name_order_with_cursor_resume_and_filename_column(fs):
    put(fs, "in/emp_2.csv", "id\n3\n4\n"); put(fs, "in/emp_1.csv", "id\n1\n2\n"); put(fs, "in/other.csv", "id\n99\n")
    c = sftp(fs)
    got = rows(c, "emp_*.csv", add_filename_column=True)
    assert [(r["id"], r["_source_file"]) for r in got] == [("1", "emp_1.csv"), ("2", "emp_1.csv"), ("3", "emp_2.csv"), ("4", "emp_2.csv")]
    resumed = [r["id"] for b in c.read("emp_*.csv", batch_size=100, cursor="3") for r in b.records]
    assert resumed == ["4"]
    with pytest.raises(ConnectorError) as e:
        rows(c, "nomatch_*.csv")
    assert e.value.code == "NOT_FOUND"
    with pytest.raises(ConnectorError) as e2:
        rows(c, "missing.csv")
    assert e2.value.code == "NOT_FOUND"


def test_large_file_streams_in_batches_and_schema_discovery(fs):
    put(fs, "in/big.csv", "id,v\n" + "".join(f"{i},x{i}\n" for i in range(5000)))
    c = sftp(fs)
    batches = list(c.read("big.csv", batch_size=1000))
    assert [len(b.records) for b in batches] == [1000] * 5 and batches[0].next_cursor == "1000"  # streamed, never one 5000-row list
    sch = c.discover_schema("big.csv")
    assert {f.name: f.type for f in sch.fields} == {"id": "integer", "v": "string"}
    put(fs, "in/dup.csv", "a,a\n1,2\n")
    with pytest.raises(ConnectorError) as e:
        rows(c, "dup.csv")
    assert e.value.code == "DUPLICATE_HEADER"
    put(fs, "in/bad.jsonl", '{"id":1}\n{nope\n')
    with pytest.raises(ConnectorError, match="line 2"):
        rows(c, "bad.jsonl")


def test_whole_file_formats_are_size_capped(fs):
    put(fs, "in/big.json", json.dumps([{"id": i, "pad": "x" * 100} for i in range(2000)]))
    with pytest.raises(ConnectorError) as e:
        rows(sftp(fs, max_bytes="50000"), "big.json")
    assert e.value.code == "TOO_LARGE"
    put(fs, "in/obj.json", '{"a": 1}')
    with pytest.raises(ConnectorError) as e2:
        rows(sftp(fs), "obj.json")
    assert e2.value.code == "BAD_SHAPE"


def test_paths_cannot_escape_base_dir_lexically_or_through_symlinks(fs):
    put(fs, "secret.csv", "id\nTOP-SECRET\n")
    c = sftp(fs)
    for bad in ("../secret.csv", "/secret.csv", "a/../../secret.csv", "/in/../secret.csv", "..\\..\\x"):
        with pytest.raises(ConnectorError) as e:
            rows(c, bad)
        assert e.value.code in ("FORBIDDEN", "NOT_FOUND"), bad
    # a symlink INSIDE base_dir whose realpath is outside it (simulated on the server: realpath reports the real target)
    put(fs, "in/link.csv", "id\nTOP-SECRET\n")
    fs.links["/in/link.csv"] = "/secret.csv"
    with pytest.raises(ConnectorError) as e:
        rows(c, "link.csv")
    assert e.value.code == "FORBIDDEN" and "TOP-SECRET" not in str(e.value)
    fs.links["/in/*.csv"] = "/secret.csv"
    put(fs, "in/glob_1.csv", "id\n1\n")
    fs.links["/in/glob_1.csv"] = "/etc/passwd"
    with pytest.raises(ConnectorError) as e2:  # globbed files are confined individually
        rows(c, "glob_*.csv")
    assert e2.value.code == "FORBIDDEN"
    fs.links["/out/via_link"] = "/etc"
    w = sftp(fs, base="/out")
    os.makedirs(os.path.join(fs.root, "out", "via_link"), exist_ok=True)
    with pytest.raises(ConnectorError) as e3:  # a target directory that is really a link out of base_dir
        w.prepare_write("via_link/x.csv")
    assert e3.value.code == "FORBIDDEN"


# ------------------------------------------------------------------ write
RECS = [{"id": i, "name": f"n{i}"} for i in range(1, 7)]


def write_all(c, obj, recs, run="r1", chunk=2, **opts):
    for seq in range(0, len(recs), chunk):
        key = f"{run}:t:{seq // chunk}"
        if c.reconcile(obj, key) is True:
            continue
        c.write(obj, recs[seq:seq + chunk], idempotency_key=key, options={"first_chunk": seq == 0, **opts})


def test_atomic_write_is_invisible_until_finalize_then_published_in_one_rename(fs):
    c = sftp(fs, base="/out")
    c.prepare_write("emp.csv")
    write_all(c, "emp.csv", RECS)
    assert not os.path.exists(os.path.join(fs.root, "out/emp.csv"))  # a downstream consumer sees NOTHING yet
    assert os.path.exists(os.path.join(fs.root, "out/emp.csv.part")) and fs.posix_renames == 0
    c.finalize_write("emp.csv", options={})
    c.finalize_write("emp.csv", options={})  # idempotent (a resumed run calls it again)
    assert fs.posix_renames == 1
    text = getf(fs, "out/emp.csv")
    assert text == "id,name\n" + "".join(f"{r['id']},{r['name']}\n" for r in RECS)  # one header, every row once, in order
    assert sorted(os.listdir(os.path.join(fs.root, "out"))) == ["emp.csv"]  # part + ledger cleaned up


def test_second_run_replaces_the_published_file_and_append_mode_accumulates(fs):
    c = sftp(fs, base="/out")
    for run in ("r1", "r2"):
        write_all(c, "emp.csv", RECS[:4], run=run); c.finalize_write("emp.csv", options={})
    assert getf(fs, "out/emp.csv").count("\n") == 5  # overwritten, not 9
    write_all(c, "log.csv", RECS[:2], run="a1", mode="append", atomic=False)
    write_all(c, "log.csv", RECS[2:4], run="a2", mode="append", atomic=False)
    assert getf(fs, "out/log.csv") == "id,name\n1,n1\n2,n2\n3,n3\n4,n4\n"  # direct write, header once, no truncation


def test_replaying_a_confirmed_chunk_is_a_noop_and_reconcile_reports_it(fs):
    c = sftp(fs, base="/out")
    assert c.reconcile("x.csv", "k0") is False
    assert c.write("x.csv", RECS[:2], idempotency_key="k0", options={"first_chunk": True}).written == 2
    assert c.reconcile("x.csv", "k0") is True
    dup = c.write("x.csv", RECS[:2], idempotency_key="k0", options={"first_chunk": True})
    assert dup.skipped_duplicate and dup.written == 0
    c.finalize_write("x.csv", options={})
    assert getf(fs, "out/x.csv").count("\n") == 3


def test_crashed_write_is_rolled_back_by_reconcile_using_the_ledger_offset(fs):
    c = sftp(fs, base="/out")
    c.write("x.csv", RECS[:2], idempotency_key="k0", options={"first_chunk": True})
    size = os.path.getsize(os.path.join(fs.root, "out/x.csv.part"))
    with open(os.path.join(fs.root, "out/x.csv.udi-ledger"), "a") as f:  # a worker died after BEGIN, mid-write
        f.write(f"BEGIN\tk1\t{size}\t/out/x.csv.part\n")
    with open(os.path.join(fs.root, "out/x.csv.part"), "a") as f:
        f.write("3,PARTI")
    fresh = sftp(fs, base="/out")  # a different process, a different connection
    assert fresh.reconcile("x.csv", "k1") is False
    assert os.path.getsize(os.path.join(fs.root, "out/x.csv.part")) == size
    fresh.write("x.csv", RECS[2:4], idempotency_key="k1", options={})
    fresh.finalize_write("x.csv", options={})
    assert getf(fs, "out/x.csv") == "id,name\n1,n1\n2,n2\n3,n3\n4,n4\n"


def test_failed_data_write_is_rolled_back_retryable_and_a_retry_does_not_duplicate(fs):
    c = sftp(fs, base="/out")
    c.write("x.csv", RECS[:2], idempotency_key="k0", options={"first_chunk": True})
    fs.fail_data_writes = True
    with pytest.raises(ConnectorError) as e:
        c.write("x.csv", RECS[2:4], idempotency_key="k1", options={})
    assert e.value.code == "NETWORK" and e.value.retryable and fs.failed_data_writes >= 1
    fs.fail_data_writes = False
    c.write("x.csv", RECS[2:4], idempotency_key="k1", options={})  # the engine's retry of the same chunk
    c.finalize_write("x.csv", options={})
    assert getf(fs, "out/x.csv") == "id,name\n1,n1\n2,n2\n3,n3\n4,n4\n"


def test_finalize_edge_cases_columns_header_only_and_ledger_retention(fs):
    c = sftp(fs, base="/out")
    c.finalize_write("empty.csv", options={"columns": ["id", "name"]})  # zero rows were produced
    assert getf(fs, "out/empty.csv") == "id,name\n"
    c.write("keep.csv", RECS[:1], idempotency_key="k", options={"first_chunk": True})
    c.finalize_write("keep.csv", options={"cleanup_ledger": False})
    assert os.path.exists(os.path.join(fs.root, "out/keep.csv.udi-ledger"))
    cols = sftp(fs, base="/out")
    cols.write("c.csv", [{"id": 1, "name": "a", "extra": "x"}], idempotency_key="k", options={"first_chunk": True, "columns": ["name", "id"], "delimiter": ";"})
    cols.finalize_write("c.csv", options={})
    assert getf(fs, "out/c.csv") == "name;id\na;1\n"


def test_prepare_write_requires_an_existing_directory_and_confines_paths(fs):
    c = sftp(fs, base="/out")
    c.prepare_write("ok.csv")
    with pytest.raises(ConnectorError) as e:
        c.prepare_write("nodir/x.csv")
    assert e.value.code == "NOT_FOUND"
    with pytest.raises(ConnectorError) as e2:
        c.write("../in/steal.csv", RECS[:1], idempotency_key="k", options={})
    assert e2.value.code == "FORBIDDEN" and not os.path.exists(os.path.join(fs.root, "in/steal.csv"))


# ------------------------------------------------------------------ through the real engine
def test_engine_flow_sftp_to_sftp_survives_a_mid_run_failure_and_publishes_exactly_once(fs):
    put(fs, "in/emp.csv", "id,name\n" + "".join(f"{i},n{i}\n" for i in range(1, 8)))
    reg = ConnectorRegistry()
    reg.register_type("sftp", SftpConnector)
    base = {"host": "127.0.0.1", "port": fs.port, "username": "svc", "password": "pw-123", "host_key_sha256": fs.fingerprint, "timeout_seconds": 10}
    reg.register_connection("src", ConnectionConfig(connector_type="sftp", settings={**base, "base_dir": "/in"}))
    reg.register_connection("dst", ConnectionConfig(connector_type="sftp", settings={**base, "base_dir": "/out"}))
    flow = Flow(code="x", chunk_size=2, nodes=[
        {"id": "s", "type": "source", "config": {"connection": "src", "object": "emp.csv"}},
        {"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"}, {"target": "name", "expr": "upper(name)"}]}},
        {"id": "t", "type": "target", "config": {"connection": "dst", "object": "emp_out.csv", "retries": 0}}],
        edges=[{"source": "s", "target": "m"}, {"source": "m", "target": "t"}])
    store = Store()
    ex = Executor(reg, store)
    rid = ex.prepare(flow)
    ok = fs.fail_data_writes
    # let chunks 0 and 1 through, then the network/disk "breaks" for chunk 2
    real_write = SftpConnector.write
    state = {"n": 0}

    def flaky(self, obj, records, **kw):
        state["n"] += 1
        fs.fail_data_writes = state["n"] == 3
        return real_write(self, obj, records, **kw)
    SftpConnector.write = flaky
    try:
        res = ex.execute(rid)
    finally:
        SftpConnector.write = real_write
        fs.fail_data_writes = ok
    assert res.status == "FAILED" and "NETWORK" in res.targets["t"]["error"] or "ConnectorError" in res.targets["t"]["error"]
    assert not os.path.exists(os.path.join(fs.root, "out/emp_out.csv"))  # never half-published
    assert os.path.exists(os.path.join(fs.root, "out/emp_out.csv.part"))
    res2 = ex.resume(rid)
    assert res2.status == "SUCCEEDED" and res2.targets["t"]["records_written"] == 7
    out = getf(fs, "out/emp_out.csv").splitlines()
    assert out[0] == "id,name" and [l.split(",")[0] for l in out[1:]] == [str(i) for i in range(1, 8)] and out[3] == "3,N3"  # exact, ordered, once
    assert sorted(os.listdir(os.path.join(fs.root, "out"))) == ["emp_out.csv"]


def test_capabilities_declare_what_sftp_supports():
    c = SftpConnector.capabilities()
    assert c.can_read and c.can_write and c.idempotency and c.schema_discovery and "private_key" in c.auth_methods

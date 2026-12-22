"""Database connection modes (fields / JDBC / Oracle TNS / ODBC / URL), credential handling, the outbound policy, and REAL driver behaviour where this machine
allows it: ODBC through the Microsoft Access driver that ships with Windows (read, write, upsert, rejects, lookups); Oracle, PostgreSQL and MySQL drivers making
REAL connection attempts to closed local ports (proving the connection parameters reach the driver and failures are reported clearly). No PostgreSQL, Oracle,
SQL Server or MySQL SERVER was used (none available to these tests)."""
import ctypes
import os
import socket
import sys

import pytest

from udi.connectors.database import DatabaseConnector
from udi.connectors.database import spec as dbspec
from udi.sdk import ConnectionConfig, ConnectorError
from udi.sdk.egress import EgressPolicy, set_policy_for_tests


def build(**s):
    return dbspec.build(s)


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()  # nothing listens here now
    return p


@pytest.fixture
def loopback_ok():
    set_policy_for_tests(EgressPolicy(allow_loopback=True, allow_private=True))
    yield
    set_policy_for_tests(None)


# ------------------------------------------------------------------ fields
def test_fields_mode_builds_driver_urls_and_destinations():
    pg = build(mode="fields", db_type="postgresql", host="db.corp.local", database="hr", options="sslmode=require")
    assert pg.url.render_as_string(hide_password=False) == "postgresql+psycopg://db.corp.local:5432/hr?sslmode=require" and pg.endpoints == [("db.corp.local", 5432)]
    my = build(mode="fields", db_type="mysql", host="m1", port="3307", database="shop")
    assert str(my.url).startswith("mysql+pymysql://m1:3307/shop") and "charset=utf8mb4" in str(my.url)
    ms = build(mode="fields", db_type="sqlserver", host="sql1", database="dw", instance="PROD")
    oc = ms.url.query["odbc_connect"]
    assert "SERVER=sql1\\PROD" in oc and "DATABASE=dw" in oc and "ODBC Driver 18 for SQL Server" in oc and ms.endpoints == [("sql1", 1433)]
    ora = build(mode="fields", db_type="oracle", host="ora1", service_name="ORCLPDB1")
    assert ora.dialect == "oracle" and "SERVICE_NAME=ORCLPDB1" in ora.connect_args["dsn"] and ora.endpoints == [("ora1", 1521)]
    assert "SID=XE" in build(mode="fields", db_type="oracle", host="ora1", sid="XE").connect_args["dsn"]
    for bad in ({"db_type": "db2", "host": "x"}, {"db_type": "postgresql", "host": "a b", "database": "x"}, {"db_type": "postgresql", "host": "h"},
                {"db_type": "oracle", "host": "h"}, {"db_type": "oracle", "host": "h", "sid": "a", "service_name": "b"}, {"db_type": "mysql", "host": "h", "port": "99999", "database": "d"},
                {"db_type": "postgresql", "host": "h", "database": "d", "options": "password=x"}):
        with pytest.raises(ConnectorError):
            dbspec.build({"mode": "fields", **bad})


# ------------------------------------------------------------------ JDBC (address format only: no Java)
@pytest.mark.parametrize("url,dialect,endpoint", [
    ("jdbc:oracle:thin:@//ora.corp.local:1521/HRPDB", "oracle", ("ora.corp.local", 1521)),
    ("jdbc:oracle:thin:@ora.corp.local:1522:ORCL", "oracle", ("ora.corp.local", 1522)),
    ("jdbc:oracle:thin:@(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=ora2)(PORT=1530))(CONNECT_DATA=(SERVICE_NAME=x)))", "oracle", ("ora2", 1530)),
    ("jdbc:postgresql://pg.corp.local/hr?ssl=true", "postgresql", ("pg.corp.local", 5432)),
    ("jdbc:sqlserver://sql.corp.local:1444;databaseName=dw;encrypt=true;trustServerCertificate=false", "mssql", ("sql.corp.local", 1444)),
    ("jdbc:mysql://my.corp.local:3306/shop?sslMode=VERIFY_IDENTITY", "mysql", ("my.corp.local", 3306)),
    ("jdbc:mariadb://maria.corp.local/shop", "mysql", ("maria.corp.local", 3306)),
])
def test_jdbc_urls_are_translated_to_native_drivers(url, dialect, endpoint):
    sp = build(mode="jdbc", jdbc_url=url)
    assert sp.dialect == dialect and sp.endpoints == [endpoint]
    if dialect == "postgresql":
        assert sp.url.query.get("sslmode") == "require"
    if dialect == "mssql":
        assert "Encrypt=yes" in sp.url.query["odbc_connect"] and "DATABASE=dw" in sp.url.query["odbc_connect"]


def test_jdbc_refuses_credentials_in_the_url_and_unknown_databases():
    for bad in ("jdbc:postgresql://h/db?user=a&password=b", "jdbc:sqlserver://h;databaseName=d;password=x", "jdbc:db2://h:50000/d", "jdbc:snowflake://acct",
                "postgresql://h/d", "jdbc:oracle:thin:@weird///"):
        with pytest.raises(ConnectorError) as e:
            build(mode="jdbc", jdbc_url=bad)
        assert "password=" not in str(e.value).lower() or "secret" in str(e.value)
    with pytest.raises(ConnectorError) as e:
        build(mode="jdbc", jdbc_url="jdbc:db2://h:50000/d")
    assert "ODBC" in str(e.value)  # points to the alternative


# ------------------------------------------------------------------ Oracle TNS (python-oracledb's own parser; thin mode, no Oracle client)
@pytest.fixture
def tns_dir(tmp_path):
    (tmp_path / "tnsnames.ora").write_text("HRPROD =\n  (DESCRIPTION =\n    (ADDRESS_LIST =\n      (ADDRESS = (PROTOCOL = TCP)(HOST = ora-a.corp.local)(PORT = 1521))\n"
                                           "      (ADDRESS = (PROTOCOL = TCP)(HOST = ora-b.corp.local)(PORT = 1522)))\n    (CONNECT_DATA = (SERVICE_NAME = hr.corp))\n  )\n"
                                           f"LOCALDB = (DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=127.0.0.1)(PORT={closed_port()}))(CONNECT_DATA=(SERVICE_NAME=x)))\n")
    return str(tmp_path)


def test_tns_alias_resolves_every_address_from_tnsnames_ora(tns_dir):
    sp = build(mode="tns", tns_alias="HRPROD", tns_admin=tns_dir)
    assert sp.endpoints == [("ora-a.corp.local", 1521), ("ora-b.corp.local", 1522)] and sp.connect_args == {"dsn": "HRPROD", "config_dir": tns_dir}
    via_jdbc = build(mode="jdbc", jdbc_url=f"jdbc:oracle:thin:@HRPROD?TNS_ADMIN={tns_dir}")
    assert via_jdbc.endpoints == sp.endpoints
    with pytest.raises(ConnectorError) as e:
        build(mode="tns", tns_alias="NOPE", tns_admin=tns_dir)
    assert "DPY-4000" in str(e.value)  # the alias is not in tnsnames.ora
    for bad in ({"tns_alias": "HRPROD"}, {"tns_alias": "x;y", "tns_admin": tns_dir}, {"tns_descriptor": "not a descriptor"}, {}):
        with pytest.raises(ConnectorError):
            dbspec.build({"mode": "tns", **bad})


def test_oracle_driver_really_attempts_the_tns_destination(tns_dir, loopback_ok):
    c = DatabaseConnector(ConnectionConfig(connector_type="database", settings={"mode": "tns", "tns_alias": "LOCALDB", "tns_admin": tns_dir,
                                                                               "username": "scott", "password": "tiger-secret"}))
    with pytest.raises(ConnectorError) as e:
        c.test_connection()
    assert e.value.code == "CONNECT_FAILED" and e.value.retryable and "DPY-6005" in str(e.value) and "tiger-secret" not in str(e.value)


def test_the_outbound_policy_applies_to_database_hosts(tns_dir):
    set_policy_for_tests(EgressPolicy())  # production default: loopback and private addresses refused
    try:
        for s in ({"mode": "tns", "tns_alias": "LOCALDB", "tns_admin": tns_dir}, {"mode": "fields", "db_type": "postgresql", "host": "127.0.0.1", "database": "x"},
                  {"mode": "fields", "db_type": "mysql", "host": "10.1.2.3", "database": "x"}, {"mode": "jdbc", "jdbc_url": "jdbc:postgresql://169.254.169.254/x"}):
            with pytest.raises(ConnectorError) as e:
                DatabaseConnector(ConnectionConfig(connector_type="database", settings=s)).test_connection()
            assert e.value.code == "EGRESS_DENIED", s
    finally:
        set_policy_for_tests(None)


def test_postgresql_and_mysql_drivers_report_unreachable_servers(loopback_ok):
    for s in ({"mode": "fields", "db_type": "postgresql", "host": "127.0.0.1", "port": closed_port(), "database": "x", "options": "connect_timeout=3"},
              {"mode": "fields", "db_type": "mysql", "host": "127.0.0.1", "port": closed_port(), "database": "x", "options": "connect_timeout=3"}):
        c = DatabaseConnector(ConnectionConfig(connector_type="database", settings={**s, "username": "u", "password": "pw-not-logged"}))
        with pytest.raises(ConnectorError) as e:
            c.test_connection()
        assert e.value.code == "CONNECT_FAILED" and "pw-not-logged" not in str(e.value), s


# ------------------------------------------------------------------ ODBC
def test_odbc_strings_dsns_and_credentials():
    dsn = build(mode="odbc", odbc_dsn="HR_PROD")
    assert dsn.kind == "odbc" and dsn.odbc == "DSN=HR_PROD" and dsn.unresolved and not dsn.endpoints
    cs = build(mode="odbc", odbc_connection_string="DRIVER={IBM DB2 ODBC DRIVER};HOSTNAME=db2.corp.local;PORT=50000;DATABASE=SAMPLE;PROTOCOL=TCPIP")
    assert cs.endpoints == [("db2.corp.local", 50000)]
    srv = build(mode="odbc", odbc_connection_string="Driver={ODBC Driver 18 for SQL Server};Server=tcp:sql.corp.local,1444;Database=dw", odbc_dialect="mssql")
    assert srv.kind == "sqlalchemy" and srv.dialect == "mssql" and srv.endpoints == [("sql.corp.local", 1444)]
    braces = dbspec.parse_odbc("DRIVER={A;B}};C};SERVER=h")
    assert braces == [("DRIVER", "A;B};C"), ("SERVER", "h")]
    withc = dbspec.with_credentials(cs, {"username": "app", "password": "p;w}x"})
    assert withc.odbc.endswith(";UID=app;PWD={p;w}}x}")  # escaped: a ; or } in the password cannot inject connection attributes
    for bad in ({"odbc_connection_string": "DRIVER={x};PWD=secret;SERVER=h"}, {"odbc_connection_string": "DRIVER={x};UID=me;SERVER=h"},
                {"odbc_connection_string": "DRIVER={x};Foo=bar"}, {"odbc_dsn": "a;b"}, {"odbc_dsn": "X", "odbc_connection_string": "DSN=X"},
                {"odbc_connection_string": "DRIVER={x;SERVER=h"}, {"odbc_dsn": "X", "odbc_dialect": "oracle"}):
        with pytest.raises(ConnectorError):
            dbspec.build({"mode": "odbc", **bad})


def test_url_mode_refuses_embedded_passwords():
    with pytest.raises(ConnectorError) as e:
        build(mode="url", url="postgresql+psycopg://u:Xq7-hunter2@h/db")
    assert "Xq7-hunter2" not in str(e.value) and "password" in str(e.value)
    assert build(url="postgresql+psycopg://h/db").endpoints == [("h", 5432)]  # mode defaults to url when a url is given


ACCESS = "Microsoft Access Driver (*.mdb, *.accdb)"


def _access_available() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import pyodbc
        return ACCESS in pyodbc.drivers()
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture
def accdb(tmp_path):
    if not _access_available():
        pytest.skip("the Microsoft Access ODBC driver is not installed on this machine")
    import pyodbc
    p = str(tmp_path / "erp.accdb").replace("/", "\\")
    fn = ctypes.windll.ODBCCP32.SQLConfigDataSourceW
    fn.argtypes = [ctypes.c_void_p, ctypes.c_ushort, ctypes.c_wchar_p, ctypes.c_void_p]
    attrs = f"CREATE_DBV12={p} General\0\0"
    buf = ctypes.create_unicode_buffer(attrs, len(attrs) + 1)
    assert fn(None, 1, ACCESS, ctypes.cast(buf, ctypes.c_void_p)) and os.path.exists(p)
    c = pyodbc.connect(f"DRIVER={{{ACCESS}}};DBQ={p};", autocommit=True)
    cur = c.cursor()
    cur.execute("CREATE TABLE customers (cust_id INTEGER PRIMARY KEY, code VARCHAR(10) NOT NULL, name VARCHAR(30), credit DOUBLE, since DATETIME)")
    cur.execute("CREATE TABLE departments (dept_id INTEGER PRIMARY KEY, name VARCHAR(40))")
    for i in range(1, 6):
        cur.execute("INSERT INTO customers VALUES (?, ?, ?, ?, ?)", i, f"C{i:03d}", f"Cust {i}", 10.5 * i, None)
    cur.executemany("INSERT INTO departments VALUES (?, ?)", [(10, "Sales"), (20, "Ops")])
    cur.execute("CREATE VIEW big_customers AS SELECT cust_id, name FROM customers WHERE credit > 20")
    c.close()
    return p


def access(p) -> DatabaseConnector:
    return DatabaseConnector(ConnectionConfig(connector_type="database", settings={"mode": "odbc", "odbc_connection_string": f"DRIVER={{{ACCESS}}};DBQ={p};"}))


def test_odbc_reads_tables_views_and_queries_for_real(accdb):
    c = access(accdb)
    c.test_connection()
    kinds = {(o["name"], o["kind"]) for o in c.list_objects()}
    assert {("customers", "table"), ("departments", "table"), ("big_customers", "view")} <= kinds
    got = [r for b in c.read("customers", batch_size=2) for r in b.records]
    assert [r["cust_id"] for r in got] == [1, 2, 3, 4, 5]  # ordered by the primary key found through the driver's index catalogue
    assert sorted(r["cust_id"] for b in c.read("big_customers", batch_size=10, options={"order_by": ["cust_id"]}) for r in b.records) == [2, 3, 4, 5]
    q = {"query": "SELECT cust_id, code FROM customers WHERE credit >= :m", "params": {"m": 30}, "order_by": ["cust_id"]}
    assert [r["code"] for b in c.read("q", batch_size=10, options=q) for r in b.records] == ["C003", "C004", "C005"]
    assert [f.name for f in c.discover_schema("q", q).fields] == ["cust_id", "code"]
    assert [f.name for f in c.discover_schema("customers").fields][:2] == ["cust_id", "code"]
    c.close()


def test_odbc_writes_upserts_rejects_and_is_exactly_once_for_real(accdb):
    c = access(accdb)
    c.prepare_write("customers")
    r = c.write("customers", [{"cust_id": "6", "code": "C006", "name": "Six", "credit": "60.5", "since": "2026-01-31"},
                              {"cust_id": "7", "code": "C007", "name": "x" * 40},          # longer than VARCHAR(30): rejected before sending
                              {"cust_id": "1", "code": "DUP", "name": "dup"}],              # the database refuses the duplicate key
                idempotency_key="a:t:0", options={})
    assert r.written == 1 and {x["index"]: x["code"] for x in r.rejected} == {1: "TOO_LONG", 2: "DB_REJECTED"}
    assert c.write("customers", [{"cust_id": "6", "code": "C006"}], idempotency_key="a:t:0").skipped_duplicate
    r = c.write("customers", [{"cust_id": 2, "code": "C002", "name": "Two (upserted)"}, {"cust_id": 8, "code": "C008", "name": "Eight"}],
                idempotency_key="a:t:1", options={"operation": "upsert"})
    assert r.written == 2 and not r.rejected
    got = {row["cust_id"]: row["name"] for b in c.read("customers", batch_size=100) for row in b.records}
    assert got[2] == "Two (upserted)" and got[8] == "Eight" and got[6] == "Six" and 7 not in got
    assert sorted(x["code"] for x in c.lookup("customers", {}, ["cust_id"], [("1",), ("8",), ("99",)], ["code"])) == ["C001", "C008"]
    assert c.reconcile("customers", "a:t:1") is True and c.reconcile("customers", "a:t:9") is False
    c.close()


def test_odbc_file_database_outside_the_allowlist_is_refused(accdb, tmp_path):
    dbspec.set_file_dirs_for_tests(str(tmp_path / "elsewhere"))
    try:
        with pytest.raises(ConnectorError) as e:
            access(accdb).test_connection()
        assert e.value.code == "EGRESS_DENIED"
    finally:
        dbspec.set_file_dirs_for_tests(str(tmp_path.parent))


def test_agent_policy_judges_every_database_mode(tns_dir, monkeypatch):
    from udi.agent.policy import AgentPolicy, PolicyDenied
    real = socket.getaddrinfo

    def gai(host, port, *a, **k):  # test DNS: *.corp.local is a private address, as on a customer network
        if str(host).endswith(".corp.local"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port or 0))]
        if str(host).endswith(".example.com"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 0))]
        return real(host, port, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", gai)
    p = AgentPolicy(allowed_types={"database"}, allowed_hosts=[".corp.local"], allowed_dirs=[], require_https=False)
    p.check("database", {"mode": "jdbc", "jdbc_url": "jdbc:postgresql://pg.corp.local/hr"})
    p.check("database", {"mode": "tns", "tns_alias": "HRPROD", "tns_admin": tns_dir})  # both addresses in tnsnames.ora are on the allowlist
    for s in ({"mode": "jdbc", "jdbc_url": "jdbc:postgresql://evil.example.com/hr"}, {"mode": "tns", "tns_alias": "LOCALDB", "tns_admin": tns_dir},
              {"mode": "odbc", "odbc_dsn": "SOMEDSN"}, {"mode": "fields", "db_type": "sqlite", "path": "C:/x/y.db"}, {"mode": "jdbc", "jdbc_url": "jdbc:db2://h/d"}):
        with pytest.raises(PolicyDenied):
            p.check("database", s)

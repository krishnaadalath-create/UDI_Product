"""How a database connection is addressed. One resolver turns the connection settings into a ConnectSpec, so the connector, the Secure Agent's destination
policy and the UI's validation all agree on what a connection will reach.

Modes (setting `mode`):
  fields  db_type (postgresql | oracle | sqlserver | mysql | mariadb | sqlite) + host / port / database | service_name | sid | path, optional `options` (k=v&k=v)
  jdbc    jdbc_url, e.g. jdbc:oracle:thin:@//host:1521/SERVICE, jdbc:postgresql://host:5432/db, jdbc:sqlserver://host:1433;databaseName=db, jdbc:mysql://host/db
          NO JAVA IS INVOLVED: the JDBC URL is the ADDRESS format; the connection is made by a native Python driver for that database (see SUPPORTED_JDBC).
  tns     Oracle Net: tns_alias + tns_admin (the directory holding tnsnames.ora), or a full tns_descriptor "(DESCRIPTION=...)". python-oracledb thin mode: no Oracle client.
  odbc    odbc_dsn (a data source an administrator configured on the machine) or odbc_connection_string ("DRIVER={...};SERVER=...;..."); odbc_dialect: generic | mssql
  url     url: a SQLAlchemy URL (the original form; kept for existing connections)

Credentials are ALWAYS the separate `username` and secret `password` (injected from the secrets store, or resolved on the Secure Agent). A password embedded in a URL,
JDBC URL or ODBC string is refused, because settings are stored and shown in clear."""
from __future__ import annotations

import contextlib
import contextvars
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

from sqlalchemy.engine import URL, make_url

from udi.sdk import ConnectorError

DB_TYPES = ("postgresql", "oracle", "sqlserver", "mysql", "mariadb", "sqlite")
DEFAULT_PORTS = {"postgresql": 5432, "oracle": 1521, "sqlserver": 1433, "mysql": 3306, "mariadb": 3306}
SUPPORTED_JDBC = ("oracle:thin", "postgresql", "sqlserver", "mysql", "mariadb", "sqlite")
DEFAULT_MSSQL_ODBC_DRIVER = "ODBC Driver 18 for SQL Server"
_SECRETISH = re.compile(r"^(pwd|password|passwd|pass|secret|token|apikey|api_key|accesskey|access_key)$", re.I)
_ODBC_HOST_KEYS = ("server", "host", "hostname", "address", "data source", "servername")
_ODBC_FILE_KEYS = ("dbq", "database file", "datasource file")


def bad(msg: str) -> ConnectorError:
    return ConnectorError(msg, "INVALID_CONFIG")


@dataclass
class ConnectSpec:
    kind: str                         # "sqlalchemy" | "odbc"
    dialect: str                      # postgresql | oracle | mssql | mysql | sqlite | odbc
    url: URL | None = None            # sqlalchemy
    connect_args: dict[str, Any] = field(default_factory=dict)
    odbc: str = ""                    # odbc connection string WITHOUT credentials (credentials are added at connect time)
    endpoints: list[tuple[str, int]] = field(default_factory=list)  # network destinations to check against the egress policy
    files: list[str] = field(default_factory=list)                  # local database files (sqlite, Access): checked against the file allowlist
    unresolved: str = ""              # why the destination could not be determined (a DSN: configured by an administrator on the machine)
    describe: str = ""                # human, secret-free description for messages and the UI


def _no_secret_params(pairs: list[tuple[str, str]], where: str) -> None:
    for k, _ in pairs:
        if _SECRETISH.match(k.strip()) or k.strip().lower() in ("user", "username", "uid", "user id"):
            raise bad(f"{where} contains '{k}': put the user name in 'username' and the password in the secret 'password' instead")


def _opts(s: dict) -> list[tuple[str, str]]:
    raw = str(s.get("options") or "").strip().lstrip("?")
    pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=False) if raw else []
    _no_secret_params(pairs, "options")
    return pairs


def _port(v: Any, default: int) -> int:
    if v in (None, ""):
        return default
    try:
        p = int(str(v))
    except ValueError as e:
        raise bad("port must be a number") from e
    if not 0 < p < 65536:
        raise bad("port must be between 1 and 65535")
    return p


def _host(v: Any) -> str:
    h = str(v or "").strip()
    if not h or re.search(r"[\s/@?#;]", h):
        raise bad("host is required and must be a plain host name or address")
    return h


# ------------------------------------------------------------------------------------------------ per database
def _pg(host: str, port: int, db: str, extra: list[tuple[str, str]], s: dict) -> ConnectSpec:
    if not db:
        raise bad("database is required for PostgreSQL")
    return ConnectSpec("sqlalchemy", "postgresql", URL.create("postgresql+psycopg", host=host, port=port, database=db, query=dict(extra)),
                       endpoints=[(host, port)], describe=f"PostgreSQL {host}:{port}/{db}")


def _mysql(host: str, port: int, db: str, extra: list[tuple[str, str]], s: dict, flavour: str = "MySQL") -> ConnectSpec:
    if not db:
        raise bad(f"database is required for {flavour}")
    return ConnectSpec("sqlalchemy", "mysql", URL.create("mysql+pymysql", host=host, port=port, database=db, query={"charset": "utf8mb4", **dict(extra)}),
                       endpoints=[(host, port)], describe=f"{flavour} {host}:{port}/{db}")


def _odbc_escape(v: str) -> str:
    return "{" + str(v).replace("}", "}}") + "}" if re.search(r"[;{}\s=]", str(v)) else str(v)


def _mssql(host: str, port: int, db: str, extra: list[tuple[str, str]], s: dict, instance: str = "") -> ConnectSpec:
    driver = str(s.get("odbc_driver") or DEFAULT_MSSQL_ODBC_DRIVER)
    server = f"{host}\\{instance}" if instance else f"{host},{port}"
    parts = [f"DRIVER={_odbc_escape(driver)}", f"SERVER={server}"] + ([f"DATABASE={_odbc_escape(db)}"] if db else []) + [f"{k}={_odbc_escape(v)}" for k, v in extra]
    return ConnectSpec("sqlalchemy", "mssql", URL.create("mssql+pyodbc", query={"odbc_connect": ";".join(parts)}), endpoints=[(host, port)],
                       describe=f"SQL Server {server}/{db or '(default database)'} via {driver}")


def _oracle_dsn(dsn: str, config_dir: str | None, describe: str) -> ConnectSpec:
    """Resolve hosts with python-oracledb's OWN parser (aliases from tnsnames.ora, multi-address descriptors), so the egress policy sees exactly what will be contacted."""
    try:
        import oracledb
    except ImportError as e:  # pragma: no cover - dependency is in requirements.txt
        raise bad("the Oracle driver (python-oracledb) is not installed") from e
    p = oracledb.ConnectParams(config_dir=config_dir) if config_dir else oracledb.ConnectParams()
    try:
        p.parse_connect_string(dsn)
    except oracledb.Error as e:
        err = e.args[0]
        code = getattr(err, "full_code", "")
        raise bad(f"Oracle connect descriptor not usable ({code}: {str(err).splitlines()[0][:160]})") from e
    hosts, ports = p.host, p.port
    hosts = hosts if isinstance(hosts, list) else [hosts]
    ports = ports if isinstance(ports, list) else [ports] * len(hosts)
    args: dict[str, Any] = {"dsn": dsn}
    if config_dir:
        args["config_dir"] = config_dir
    return ConnectSpec("sqlalchemy", "oracle", URL.create("oracle+oracledb"), connect_args=args, endpoints=[(h, int(pt or 1521)) for h, pt in zip(hosts, ports) if h],
                       describe=describe)


# ------------------------------------------------------------------------------------------------ modes
def _fields(s: dict) -> ConnectSpec:
    t = str(s.get("db_type") or "").lower()
    if t not in DB_TYPES:
        raise bad(f"db_type must be one of {', '.join(DB_TYPES)}")
    if t == "sqlite":
        path = str(s.get("path") or s.get("database") or "").strip()
        if not path:
            raise bad("path (the database file) is required for SQLite")
        return ConnectSpec("sqlalchemy", "sqlite", URL.create("sqlite", database=path), files=[path], describe=f"SQLite file {os.path.basename(path)}")
    extra = _opts(s)
    host, port = _host(s.get("host")), _port(s.get("port"), DEFAULT_PORTS[t])
    if t == "postgresql":
        return _pg(host, port, str(s.get("database") or ""), extra, s)
    if t in ("mysql", "mariadb"):
        return _mysql(host, port, str(s.get("database") or ""), extra, s, "MariaDB" if t == "mariadb" else "MySQL")
    if t == "sqlserver":
        return _mssql(host, port, str(s.get("database") or ""), extra, s, str(s.get("instance") or ""))
    svc, sid = str(s.get("service_name") or "").strip(), str(s.get("sid") or "").strip()
    if bool(svc) == bool(sid):
        raise bad("give exactly one of service_name or sid for Oracle")
    dsn = f"(DESCRIPTION=(ADDRESS=(PROTOCOL={'TCPS' if str(s.get('protocol', '')).lower() == 'tcps' else 'TCP'})(HOST={host})(PORT={port}))" \
          f"(CONNECT_DATA=({'SERVICE_NAME' if svc else 'SID'}={svc or sid})))"
    return _oracle_dsn(dsn, None, f"Oracle {host}:{port}/{svc or sid}")


_JDBC = re.compile(r"^jdbc:([a-z0-9]+(?::thin)?)[:@]", re.I)


def _jdbc(s: dict) -> ConnectSpec:
    u = str(s.get("jdbc_url") or "").strip()
    if not u.lower().startswith("jdbc:"):
        raise bad("jdbc_url must start with jdbc:")
    low = u.lower()
    if low.startswith("jdbc:oracle:thin:@"):
        rest = u[len("jdbc:oracle:thin:@"):]
        tns_admin = None
        if "?" in rest and not rest.startswith("("):
            rest, q = rest.split("?", 1)
            qs = parse_qsl(q)
            _no_secret_params(qs, "jdbc_url")
            tns_admin = dict((k.upper(), v) for k, v in qs).get("TNS_ADMIN")
        if rest.startswith("("):
            return _oracle_dsn(rest, None, "Oracle (JDBC descriptor)")
        if rest.startswith("//"):
            return _oracle_dsn(rest[2:], None, f"Oracle {rest[2:]}")
        m = re.fullmatch(r"([^:/]+):(\d+):([A-Za-z0-9_$#.]+)", rest)  # host:port:SID (old style)
        if m:
            h, p, sid = m.groups()
            return _oracle_dsn(f"(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST={h})(PORT={p}))(CONNECT_DATA=(SID={sid})))", None, f"Oracle {h}:{p}:{sid}")
        if re.fullmatch(r"[^:/]+(:\d+)?/[A-Za-z0-9_$#.\-]+", rest):  # host[:port]/service
            return _oracle_dsn(rest, None, f"Oracle {rest}")
        if re.fullmatch(r"[A-Za-z0-9_.\-]+", rest):  # a TNS alias (JDBC 18.3+ form), needs TNS_ADMIN
            if not tns_admin:
                raise bad("a JDBC TNS alias needs ?TNS_ADMIN=<directory with tnsnames.ora>")
            return _oracle_dsn(rest, tns_admin, f"Oracle TNS alias {rest}")
        raise bad("unrecognised Oracle JDBC URL; use jdbc:oracle:thin:@//host:port/service, @host:port:SID, @(DESCRIPTION=...) or @alias?TNS_ADMIN=dir")
    m = re.match(r"^jdbc:(postgresql|mysql|mariadb)://([^/:?;]+)(?::(\d+))?(?:/([^?;]*))?(?:\?(.*))?$", u, re.I)
    if m:
        sub, host, port, db, q = m.groups()
        qs = parse_qsl(q or "")
        _no_secret_params(qs, "jdbc_url")
        sub = sub.lower()
        if sub == "postgresql":
            extra = [("sslmode", "require")] if dict(qs).get("ssl", "").lower() == "true" else []
            extra += [(k, v) for k, v in qs if k.lower() == "sslmode"]
            return _pg(_host(host), _port(port, 5432), db or "", extra, s)
        extra = [("ssl_verify_identity", "true")] if dict((k.lower(), v.lower()) for k, v in qs).get("sslmode") == "verify_identity" else []
        return _mysql(_host(host), _port(port, 3306), db or "", extra, s, "MariaDB" if sub == "mariadb" else "MySQL")
    m = re.match(r"^jdbc:sqlserver://([^;:\\]+)(?:\\([^;:]+))?(?::(\d+))?(;.*)?$", u, re.I)
    if m:
        host, instance, port, props = m.groups()
        kv = [tuple(p.split("=", 1)) for p in (props or "").split(";") if "=" in p]
        _no_secret_params(kv, "jdbc_url")
        d = {k.lower(): v for k, v in kv}
        extra = []
        if "encrypt" in d:
            extra.append(("Encrypt", "yes" if d["encrypt"].lower() == "true" else "no"))
        if "trustservercertificate" in d:
            extra.append(("TrustServerCertificate", "yes" if d["trustservercertificate"].lower() == "true" else "no"))
        return _mssql(_host(host), _port(port, 1433), d.get("databasename") or d.get("database") or "", extra, s, instance or "")
    m = re.match(r"^jdbc:sqlite:(.+)$", u, re.I)
    if m:
        return _fields({"db_type": "sqlite", "path": m.group(1)})
    sub = _JDBC.match(u)
    raise bad(f"JDBC subprotocol '{sub.group(1) if sub else u[5:20]}' is not supported here (no Java is used; supported: {', '.join(SUPPORTED_JDBC)}). "
              "For other databases use ODBC with the vendor's ODBC driver.")


def _tns(s: dict) -> ConnectSpec:
    desc = str(s.get("tns_descriptor") or "").strip()
    alias = str(s.get("tns_alias") or "").strip()
    if bool(desc) == bool(alias):
        raise bad("give either tns_alias (with tns_admin) or a full tns_descriptor")
    if desc:
        if not desc.startswith("("):
            raise bad("tns_descriptor must be a full (DESCRIPTION=...) string")
        return _oracle_dsn(desc, None, "Oracle (TNS descriptor)")
    admin = str(s.get("tns_admin") or os.environ.get("TNS_ADMIN") or "").strip()
    if not admin:
        raise bad("tns_admin (the directory holding tnsnames.ora) is required with tns_alias")
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", alias):
        raise bad("tns_alias may contain letters, digits and _ . - only")
    return _oracle_dsn(alias, admin, f"Oracle TNS alias {alias}")


def parse_odbc(cs: str) -> list[tuple[str, str]]:
    """Split an ODBC connection string, honouring {braced values; with;semicolons}."""
    out, i, n = [], 0, len(cs)
    while i < n:
        j = cs.find("=", i)
        if j < 0:
            if cs[i:].strip():
                raise bad("odbc_connection_string must be key=value pairs separated by ;")
            break
        key = cs[i:j].strip()
        i = j + 1
        if i < n and cs[i] == "{":
            k, val = i + 1, []
            while k < n:
                if cs[k] == "}" and k + 1 < n and cs[k + 1] == "}":
                    val.append("}"); k += 2; continue
                if cs[k] == "}":
                    break
                val.append(cs[k]); k += 1
            if k >= n:
                raise bad("unbalanced { in odbc_connection_string")
            value, i = "".join(val), k + 1
            while i < n and cs[i] != ";":
                i += 1
        else:
            k = cs.find(";", i)
            k = n if k < 0 else k
            value, i = cs[i:k].strip(), k
        if key:
            out.append((key, value))
        i += 1  # skip ';'
    return out


def _odbc(s: dict) -> ConnectSpec:
    dsn, cs = str(s.get("odbc_dsn") or "").strip(), str(s.get("odbc_connection_string") or "").strip()
    if bool(dsn) == bool(cs):
        raise bad("give either odbc_dsn or odbc_connection_string")
    dialect = str(s.get("odbc_dialect") or "generic").lower()
    if dialect not in ("generic", "mssql"):
        raise bad("odbc_dialect must be generic or mssql")
    if dsn:
        if re.search(r"[;{}=]", dsn):
            raise bad("odbc_dsn is the NAME of a data source; use odbc_connection_string for a full string")
        pairs = [("DSN", dsn)]
    else:
        pairs = parse_odbc(cs)
    _no_secret_params(pairs, "the ODBC connection string")
    low = {k.lower(): v for k, v in pairs}
    endpoints, files, unresolved = [], [], ""
    if dsn or "dsn" in low:
        unresolved = "an ODBC DSN: its destination is configured by an administrator on the machine that runs the connection"
    else:
        for k in _ODBC_FILE_KEYS:
            if low.get(k):
                files.append(low[k])
        for k in _ODBC_HOST_KEYS:
            if low.get(k):
                srv = low[k].strip()
                if srv.lower().startswith("tcp:"):
                    srv = srv[4:]
                host, port = srv, 0
                if "," in srv:
                    host, p = srv.split(",", 1)
                    port = _port(p.strip(), 0)
                host = host.split("\\")[0]
                if low.get("port"):
                    port = _port(low["port"], 0)
                endpoints.append((host.strip(), port or 1433))
                break
        if not endpoints and not files:
            raise bad("cannot tell where this ODBC connection string connects to: include SERVER=host[,port] (or HOST=), DBQ=<file>, or use an administrator-configured DSN")
    text = ";".join(f"{k}={_odbc_escape(v)}" for k, v in pairs)
    if dialect == "mssql":
        return ConnectSpec("sqlalchemy", "mssql", URL.create("mssql+pyodbc", query={"odbc_connect": text}), endpoints=endpoints, files=files, unresolved=unresolved,
                           describe=f"SQL Server via ODBC ({'DSN ' + dsn if dsn else 'connection string'})")
    return ConnectSpec("odbc", "odbc", odbc=text, endpoints=endpoints, files=files, unresolved=unresolved,
                       describe=f"ODBC {'DSN ' + dsn if dsn else (low.get('driver') or 'connection string')}")


def _url(s: dict) -> ConnectSpec:
    raw = str(s.get("url") or "").strip()
    if not raw:
        raise bad("url is required")
    try:
        u = make_url(raw)
    except Exception as e:  # noqa: BLE001
        raise bad("url is not a valid SQLAlchemy URL") from e
    if u.password:
        raise bad("the url contains a password: put it in the secret 'password' instead")
    _no_secret_params(list(u.query.items()) if u.query else [], "url")
    name = u.get_backend_name()
    if name == "sqlite":
        files = [u.database] if u.database and u.database != ":memory:" else []
        return ConnectSpec("sqlalchemy", "sqlite", u, files=files, describe="SQLite file")
    if not u.host:
        if name == "oracle":
            return ConnectSpec("sqlalchemy", "oracle", u, unresolved="an Oracle URL without a host", describe="Oracle")
        raise bad("the url has no host")
    port = u.port or DEFAULT_PORTS.get({"mssql": "sqlserver"}.get(name, name), 0)
    return ConnectSpec("sqlalchemy", {"mariadb": "mysql"}.get(name, name), u, endpoints=[(u.host, port)], describe=f"{name} {u.host}:{port}/{u.database or ''}")


def build(settings: dict) -> ConnectSpec:
    s = {k: v for k, v in settings.items() if not str(k).startswith("_")}
    mode = str(s.get("mode") or ("url" if s.get("url") else "fields")).lower()
    builders = {"fields": _fields, "jdbc": _jdbc, "tns": _tns, "odbc": _odbc, "url": _url}
    if mode not in builders:
        raise bad(f"mode must be one of {', '.join(builders)}")
    return builders[mode](s)


def with_credentials(spec: ConnectSpec, settings: dict) -> ConnectSpec:
    """Attach username/password (never part of the stored address). For ODBC they are appended as UID/PWD, escaped."""
    user, pw = settings.get("username"), settings.get("password")
    if spec.kind == "odbc":
        extra = (f";UID={_odbc_escape(user)}" if user else "") + (f";PWD={_odbc_escape(pw)}" if pw else "")
        return ConnectSpec(**{**spec.__dict__, "odbc": spec.odbc + extra})
    url = spec.url
    if url is not None and url.get_backend_name() == "mssql" and "odbc_connect" in (url.query or {}):
        oc = url.query["odbc_connect"] + (f";UID={_odbc_escape(user)}" if user else "") + (f";PWD={_odbc_escape(pw)}" if pw else "")
        url = url.update_query_dict({"odbc_connect": oc})
    else:
        if user:
            url = url.set(username=str(user))
        if pw:
            url = url.set(password=str(pw))
    return ConnectSpec(**{**spec.__dict__, "url": url})


def check_destinations(spec: ConnectSpec) -> None:
    """The control plane's (and the agent's) outbound policy, applied to database destinations. Local database files must be under UDI_DATABASE_FILE_DIRS:
    without that, anyone allowed to configure a connection could open any file the server can read (including UDI's own database)."""
    from udi.sdk.egress import EgressDenied, get_policy
    pol = get_policy()
    for host, port in spec.endpoints:
        try:
            pol.resolve(host, port)
        except EgressDenied as e:
            raise ConnectorError(f"destination refused by the outbound-connection policy: {e}", "EGRESS_DENIED") from e
    for f in spec.files:
        check_file(f)


_FILE_DIRS_CTX: "contextvars.ContextVar[list[str] | None]" = contextvars.ContextVar("udi_db_file_dirs", default=None)


@contextlib.contextmanager
def file_dirs_context(dirs: list[str]):
    """The Secure Agent runs each instruction with ITS allowed directories (it has already checked the connection against them)."""
    tok = _FILE_DIRS_CTX.set([os.path.realpath(d) for d in dirs if d])
    try:
        yield
    finally:
        _FILE_DIRS_CTX.reset(tok)


def file_dirs() -> list[str]:
    scoped = _FILE_DIRS_CTX.get()
    if scoped is not None:
        return scoped
    return [os.path.realpath(d) for d in re.split(r"[,;]", _FILE_DIRS_OVERRIDE if _FILE_DIRS_OVERRIDE is not None else os.environ.get("UDI_DATABASE_FILE_DIRS", "")) if d.strip()]


_FILE_DIRS_OVERRIDE: str | None = None


def set_file_dirs_for_tests(dirs: str | None) -> None:
    global _FILE_DIRS_OVERRIDE
    _FILE_DIRS_OVERRIDE = dirs


def check_file(path: str) -> None:
    allowed = file_dirs()
    if not allowed:
        raise ConnectorError("file-based databases (SQLite, Access) are disabled: an administrator must list the allowed directories in UDI_DATABASE_FILE_DIRS",
                             "EGRESS_DENIED")
    real = os.path.realpath(path)
    if not any(real == d or real.startswith(d.rstrip(os.sep) + os.sep) for d in allowed):
        raise ConnectorError("the database file is outside the directories allowed by UDI_DATABASE_FILE_DIRS", "EGRESS_DENIED")


def safe_odbc_for_display(text: str) -> str:
    return ";".join(f"{k}={'***' if _SECRETISH.match(k) else v}" for k, v in parse_odbc(text))



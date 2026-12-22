"""Two ways to talk to a database, behind one small interface:

  SaBackend    SQLAlchemy dialects (PostgreSQL/psycopg, Oracle/python-oracledb, SQL Server/pyodbc, MySQL & MariaDB/PyMySQL, SQLite)
  OdbcBackend  raw ODBC through pyodbc, for any database that has an ODBC driver and no SQLAlchemy dialect here (Access, DB2, Informix, Teradata, ...)

Every identifier that reaches SQL text was first found in the database's own catalog (tables, views, columns, the result columns of a query) and is then
quoted by the backend; every VALUE is a bound parameter. Statements are written with `:name` binds; the ODBC backend converts them to `?`."""
from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterator

from udi.connectors.database.coerce import Col, family_of
from udi.connectors.database.spec import ConnectSpec
from udi.connectors.database.sqltext import to_qmark
from udi.sdk import ConnectorError

LEDGER = "udi_write_ledger"


@dataclass
class TableInfo:
    name: str                 # the catalog's own spelling
    schema: str | None
    kind: str                 # table | view
    columns: list[Col]
    pk: list[str] = field(default_factory=list)

    def col(self, name: str) -> Col | None:
        return next((c for c in self.columns if c.name == name), None) or next((c for c in self.columns if c.name.lower() == name.lower()), None)


def clean_db_message(e: BaseException) -> str:
    """First line of a driver message, without the row values some databases echo (business data does not belong in an error message)."""
    orig = getattr(e, "orig", None) or e
    msg = str(orig.args[1] if isinstance(getattr(orig, "args", None), tuple) and len(orig.args) > 1 and isinstance(orig.args[1], str) else orig)
    msg = msg.strip().splitlines()[0] if msg.strip() else type(orig).__name__
    msg = re.sub(r"\(([^()]*)\)=\(([^()]*)\)", r"(\1)=(…)", msg)
    msg = re.sub(r"(duplicate key value is|value is) \([^)]*\)", r"\1 (…)", msg, flags=re.I)
    msg = re.sub(r"\[Microsoft\]|\[ODBC[^\]]*\]|\[SQL Server[^\]]*\]", "", msg).strip()
    return f"{type(orig).__name__}: {msg[:220]}"


def unique_names(names: list[str]) -> list[str]:
    """Rows become {column: value}; two result columns with the same name would silently lose one value. Refuse instead."""
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ConnectorError(f"the query returns more than one column named {', '.join(dup)}: give them distinct aliases", "INVALID_QUERY")
    return names


def split_name(obj: str) -> tuple[str | None, str]:
    obj = (obj or "").strip()
    if not obj or len(obj) > 300 or re.search(r"[;'\"`\[\]\x00-\x1f]|--|/\*", obj):
        raise ConnectorError("a table or view name may only be NAME or SCHEMA.NAME (no quotes, semicolons or comments)", "INVALID_CONFIG")
    if "." in obj:
        sch, name = obj.rsplit(".", 1)
        return sch.strip() or None, name.strip()
    return None, obj


class Backend:
    dialect = "generic"

    # --- to implement
    def close(self) -> None: ...
    def test(self) -> None: ...
    def objects(self, kind: str | None, schema: str | None, search: str, limit: int) -> list[dict]: ...
    def describe(self, obj: str) -> TableInfo: ...
    def quote(self, ident: str) -> str: ...
    def read(self, sql: str, params: dict, batch: int) -> Iterator[list[dict]]: ...
    def query_columns(self, sql: str, params: dict) -> list[Col]: ...  # `sql` MUST already have passed sqltext.check_read_only (the connector does)
    def transaction(self): ...           # context manager -> Tx
    def ensure_ledger(self) -> None: ...

    # --- shared
    def qualified(self, t: TableInfo) -> str:
        return (self.quote(t.schema) + "." if t.schema else "") + self.quote(t.name)

    def adapt(self, v: Any) -> Any:
        """Last-step conversion of an already-typed value for THIS driver (most drivers bind Decimal, date and datetime natively)."""
        return v

    def subquery_alias(self, sql: str, alias: str) -> str:
        return f"({sql}) {alias}" if self.dialect == "oracle" else f"({sql}) AS {alias}"


class Tx:
    """A transaction. `savepoint()` isolates one statement where the database supports it (SQLAlchemy backend); the ODBC backend relies on the
    database's statement-level atomicity instead (true for SQL Server, Oracle, MySQL, DB2, Access; NOT for PostgreSQL, whose failed statement aborts the
    transaction: use on_row_error=fail_chunk with PostgreSQL over ODBC)."""
    def execute(self, sql: str, params: dict | None = None) -> int: ...
    def executemany(self, sql: str, rows: list[dict]) -> None: ...
    def fetch(self, sql: str, params: dict | None = None) -> list[dict]: ...
    def savepoint(self): ...


ROW_LEVEL = ("IntegrityError", "DataError")  # the database refused a VALUE: isolate the row; anything else (permissions, missing objects, syntax) is not a row problem


def _err(e: BaseException, what: str) -> ConnectorError:
    name = type(getattr(e, "orig", None) or e).__name__
    transient = name in ("OperationalError", "InterfaceError") and not any(w in str(e).lower() for w in ("constraint", "not null", "duplicate"))
    code = "CONNECT_FAILED" if transient else ("DB_ROW_ERROR" if name in ROW_LEVEL else "DB_ERROR")
    return ConnectorError(f"{what} failed: {clean_db_message(e)}", code, transient)


# ================================================================================================= SQLAlchemy
class SaBackend(Backend):
    def __init__(self, spec: ConnectSpec):
        from sqlalchemy import create_engine
        self.spec = spec
        self.dialect = spec.dialect
        kw: dict[str, Any] = {"future": True, "pool_pre_ping": True}
        if spec.connect_args:
            kw["connect_args"] = dict(spec.connect_args)
        self.engine = create_engine(spec.url, **kw)
        self._insp = None
        self._info: dict[str, TableInfo] = {}

    def close(self) -> None:
        self.engine.dispose()

    def adapt(self, v: Any) -> Any:
        if self.dialect != "sqlite":
            return v
        import datetime as _dt
        from decimal import Decimal
        if isinstance(v, Decimal):  # the sqlite3 module cannot bind Decimal; NUMERIC affinity stores the text as a number
            return str(v)
        if isinstance(v, _dt.datetime):
            return v.isoformat(sep=" ")
        if isinstance(v, (_dt.date, _dt.time)):  # sqlite3's default date adapters are deprecated
            return v.isoformat()
        return v

    def _inspector(self):
        from sqlalchemy import inspect
        if self._insp is None:
            self._insp = inspect(self.engine)
        return self._insp

    def test(self) -> None:
        from sqlalchemy.exc import DBAPIError
        try:
            with self.engine.connect() as c:
                c.exec_driver_sql("SELECT 1 FROM DUAL" if self.dialect == "oracle" else "SELECT 1")
        except DBAPIError as e:
            raise ConnectorError(f"connection failed: {clean_db_message(e)}", "CONNECT_FAILED", True) from e
        except Exception as e:  # noqa: BLE001 - driver errors raised outside DBAPIError (e.g. a missing ODBC driver)
            raise ConnectorError(f"connection failed: {type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}", "CONNECT_FAILED", True) from e

    def objects(self, kind, schema, search, limit):
        from sqlalchemy.exc import DBAPIError
        try:
            insp = self._inspector()
            out = []
            if kind in (None, "", "table"):
                out += [{"name": n, "schema": schema, "kind": "table"} for n in insp.get_table_names(schema=schema)]
            if kind in (None, "", "view"):
                out += [{"name": n, "schema": schema, "kind": "view"} for n in insp.get_view_names(schema=schema)]
        except DBAPIError as e:
            raise _err(e, "listing tables") from e
        s = (search or "").lower()
        out = [o for o in out if o["name"] != LEDGER and (not s or s in o["name"].lower())]
        return sorted(out, key=lambda o: (o["kind"], o["name"].lower()))[:limit]

    def describe(self, obj: str) -> TableInfo:
        if obj in self._info:
            return self._info[obj]
        from sqlalchemy.exc import DBAPIError
        schema, name = split_name(obj)
        try:
            insp = self._inspector()
            kind = None
            if insp.has_table(name, schema=schema):  # SQLAlchemy 2 answers True for views too: ask the view list which one it is
                kind = "view" if name in set(insp.get_view_names(schema=schema)) else "table"
            else:
                views = insp.get_view_names(schema=schema)
                match = next((v for v in views if v == name), None) or next((v for v in views if v.lower() == name.lower()), None)
                if match:
                    name, kind = match, "view"
                else:
                    tables = insp.get_table_names(schema=schema)
                    match = next((t for t in tables if t.lower() == name.lower()), None)
                    if match:
                        name, kind = match, "table"
            if not kind:
                raise ConnectorError(f"table or view '{obj}' not found", "NOT_FOUND")
            cols = insp.get_columns(name, schema=schema)
            pk = (insp.get_pk_constraint(name, schema=schema) or {}).get("constrained_columns") or [] if kind == "table" else []
        except DBAPIError as e:
            raise _err(e, f"reading the definition of '{obj}'") from e
        info = TableInfo(name=name, schema=schema, kind=kind, pk=list(pk), columns=[
            Col(name=c["name"], family=family_of(str(c["type"])), nullable=bool(c.get("nullable", True)), length=getattr(c["type"], "length", None),
                has_default=c.get("default") is not None or bool(c.get("autoincrement") is True) or bool(c.get("identity")), type_name=str(c["type"]))
            for c in cols])
        self._info[obj] = info
        return info

    def quote(self, ident: str) -> str:
        return self.engine.dialect.identifier_preparer.quote(ident)

    @contextlib.contextmanager
    def _read_only(self):
        from sqlalchemy.exc import DBAPIError
        with self.engine.connect() as c:
            try:
                if self.dialect in ("postgresql", "oracle", "mysql"):
                    c.exec_driver_sql("SET TRANSACTION READ ONLY")
                elif self.dialect == "sqlite":
                    c.exec_driver_sql("PRAGMA query_only = ON")
            except DBAPIError:
                pass  # not supported in this configuration: the text guard and a read-only login remain
            try:
                yield c
            finally:
                if self.dialect == "sqlite":
                    with contextlib.suppress(Exception):
                        c.rollback()
                        c.exec_driver_sql("PRAGMA query_only = OFF")

    def read(self, sql, params, batch):
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError
        try:
            with self._read_only() as c:
                res = c.execution_options(stream_results=True).execute(text(sql), params or {})
                keys = unique_names(list(res.keys()))
                while True:
                    rows = res.fetchmany(batch)
                    if not rows:
                        break
                    yield [dict(zip(keys, r)) for r in rows]
        except DBAPIError as e:
            raise _err(e, "reading") from e

    def query_columns(self, sql, params):
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError
        try:
            with self._read_only() as c:
                res = c.execute(text(f"SELECT * FROM {self.subquery_alias(sql, 'udi_q')} WHERE 1 = 0"), params or {})  # nosec B608 - identifiers from the catalogue, quoted; values bound; user SQL already passed check_read_only
                desc = res.cursor.description if res.cursor is not None else []
                names = list(res.keys())
        except DBAPIError as e:
            raise ConnectorError(f"the query cannot be run: {clean_db_message(e)}", "INVALID_QUERY") from e
        types = {d[0]: d[1] for d in (desc or [])}
        return [Col(name=n, family=_family_from_dbapi(types.get(n), self.dialect)) for n in names]

    @contextlib.contextmanager
    def transaction(self):
        from sqlalchemy.exc import DBAPIError
        try:
            with self.engine.begin() as c:
                yield _SaTx(c)
        except ConnectorError:
            raise
        except DBAPIError as e:
            raise _err(e, "writing") from e

    def ensure_ledger(self) -> None:
        from sqlalchemy import Column, MetaData, String, Table
        md = MetaData()
        t = Table(LEDGER, md, Column("idem_key", String(250), primary_key=True), Column("object_name", String(200), primary_key=True))
        t.create(self.engine, checkfirst=True)


class _SaTx(Tx):
    def __init__(self, c):
        self.c = c

    def execute(self, sql, params=None):
        from sqlalchemy import text
        return self.c.execute(text(sql), params or {}).rowcount

    def executemany(self, sql, rows):
        from sqlalchemy import text
        if rows:
            self.c.execute(text(sql), rows)

    def fetch(self, sql, params=None):
        from sqlalchemy import text
        res = self.c.execute(text(sql), params or {})
        keys = list(res.keys())
        return [dict(zip(keys, r)) for r in res.fetchall()]

    @contextlib.contextmanager
    def savepoint(self):
        sp = self.c.begin_nested()
        try:
            yield
            sp.commit()
        except BaseException:
            sp.rollback()
            raise


_PG_OIDS = {16: "boolean", 20: "integer", 21: "integer", 23: "integer", 26: "integer", 700: "float", 701: "float", 1700: "decimal", 25: "string",
             1042: "string", 1043: "string", 19: "string", 2950: "string", 1082: "date", 1114: "datetime", 1184: "datetime", 1083: "time", 17: "binary"}
_MYSQL_CODES = {0: "decimal", 246: "decimal", 1: "integer", 2: "integer", 3: "integer", 8: "integer", 9: "integer", 13: "integer", 4: "float", 5: "float",
                7: "datetime", 12: "datetime", 10: "date", 11: "time", 15: "string", 253: "string", 254: "string", 247: "string", 245: "string", 16: "integer"}


def family_from_value(v: Any) -> str:
    import datetime as _dt
    from decimal import Decimal
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, Decimal):
        return "decimal"
    if isinstance(v, float):
        return "float"
    if isinstance(v, _dt.datetime):
        return "datetime"
    if isinstance(v, _dt.date):
        return "date"
    if isinstance(v, _dt.time):
        return "time"
    if isinstance(v, str):
        return "string"
    return "other"


def _family_from_dbapi(type_code: Any, dialect: str = "") -> str:
    """Type family of a RESULT column from cursor.description. Drivers differ: psycopg gives PostgreSQL type OIDs, PyMySQL its field codes, python-oracledb
    DbType objects, pyodbc Python classes, sqlite3 nothing at all. Unknown -> 'other' (the caller then looks at a value)."""
    if type_code is None:
        return "other"
    if isinstance(type_code, int) and not isinstance(type_code, bool):
        return (_PG_OIDS if dialect == "postgresql" else _MYSQL_CODES if dialect == "mysql" else {}).get(type_code, "other")
    name = getattr(type_code, "__name__", None) or getattr(type_code, "name", None) or str(type_code)
    if isinstance(type_code, type):
        return {"int": "integer", "float": "float", "Decimal": "decimal", "str": "string", "bool": "boolean", "date": "date", "datetime": "datetime",
                "time": "time", "bytes": "binary", "bytearray": "binary"}.get(type_code.__name__, "other")
    return family_of(name)


# ================================================================================================= raw ODBC
class OdbcBackend(Backend):
    dialect = "odbc"

    def __init__(self, spec: ConnectSpec, timeout: int = 15):
        try:
            import pyodbc  # noqa: F401  (fail early with a clear message)
        except ImportError as e:  # pragma: no cover - in requirements
            raise ConnectorError("ODBC support needs the pyodbc package and an ODBC driver manager", "INVALID_CONFIG") from e
        self.spec, self.timeout = spec, timeout
        self._q: str | None = None
        self._info: dict[str, TableInfo] = {}
        self._conn = None

    def _connect(self, readonly: bool = False):
        import pyodbc
        try:
            return pyodbc.connect(self.spec.odbc, autocommit=False, timeout=self.timeout, readonly=readonly)
        except pyodbc.Error as e:
            raise ConnectorError(f"connection failed: {clean_db_message(e)}", "CONNECT_FAILED", True) from e

    def conn(self):
        if self._conn is None:
            self._conn = self._connect()
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None

    def test(self) -> None:
        c = self._connect()
        try:
            c.getinfo(__import__("pyodbc").SQL_DBMS_NAME)
        finally:
            c.close()

    def quote(self, ident: str) -> str:
        import pyodbc
        if self._q is None:
            q = (self.conn().getinfo(pyodbc.SQL_IDENTIFIER_QUOTE_CHAR) or '"').strip() or '"'
            self._q = q
        q = self._q
        if q == "`":
            return "`" + ident.replace("`", "``") + "`"
        if q == "[":  # some drivers report [ ]
            return "[" + ident.replace("]", "]]") + "]"
        return q + ident.replace(q, q + q) + q

    def objects(self, kind, schema, search, limit):
        import pyodbc
        types = {"table": "TABLE", "view": "VIEW"}
        out = []
        try:
            cur = self.conn().cursor()
            for k in ([kind] if kind in types else ["table", "view"]):
                for r in cur.tables(schema=schema, tableType=types[k]).fetchall():
                    out.append({"name": r.table_name, "schema": r.table_schem, "kind": k})
        except pyodbc.Error as e:
            raise _err(e, "listing tables") from e
        s = (search or "").lower()
        out = [o for o in out if o["name"] != LEDGER and not o["name"].startswith("MSys") and (not s or s in o["name"].lower())]
        return sorted(out, key=lambda o: (o["kind"], o["name"].lower()))[:limit]

    def describe(self, obj: str) -> TableInfo:
        if obj in self._info:
            return self._info[obj]
        import pyodbc
        schema, name = split_name(obj)
        cur = self.conn().cursor()
        try:
            found = [r for r in cur.tables(table=name, schema=schema).fetchall() if r.table_type in ("TABLE", "VIEW")]
            if not found:  # case-insensitive fallback
                found = [r for r in cur.tables(schema=schema).fetchall() if r.table_name.lower() == name.lower() and r.table_type in ("TABLE", "VIEW")]
            if not found:
                raise ConnectorError(f"table or view '{obj}' not found", "NOT_FOUND")
            r = found[0]
            name, schema, kind = r.table_name, r.table_schem or schema, "view" if r.table_type == "VIEW" else "table"
            cols = [Col(name=c.column_name, family=family_of(c.type_name or ""), nullable=c.nullable != 0, type_name=c.type_name or "",
                        length=(c.column_size if family_of(c.type_name or "") == "string" else None), has_default=bool(getattr(c, "column_def", None)))
                    for c in cur.columns(table=name, schema=schema).fetchall()]
            pk: list[str] = []
            if kind == "table":
                try:
                    pk = [p.column_name for p in cur.primaryKeys(name, schema=schema).fetchall()]
                except pyodbc.Error:  # not every driver implements SQLPrimaryKeys (Access does not): use the primary unique index
                    stats = [s for s in cur.statistics(name, schema=schema, unique=True).fetchall() if s.column_name]
                    by_index: dict[str, list] = {}
                    for s in stats:
                        by_index.setdefault(s.index_name or "", []).append(s)
                    pidx = next((k for k in by_index if k and k.lower() in ("primarykey", "pk") or k.lower().startswith("pk_")), None) or (next(iter(by_index)) if by_index else None)
                    pk = [s.column_name for s in sorted(by_index.get(pidx, []), key=lambda s: s.ordinal_position or 0)] if pidx is not None else []
        except pyodbc.Error as e:
            raise _err(e, f"reading the definition of '{obj}'") from e
        info = TableInfo(name=name, schema=schema, kind=kind, columns=cols, pk=pk)
        self._info[obj] = info
        return info

    def read(self, sql, params, batch):
        import pyodbc
        q, values = to_qmark(sql, params or {})
        c = self._connect(readonly=True)
        try:
            cur = c.cursor()
            cur.execute(q, values)
            names = unique_names([d[0] for d in cur.description])
            while True:
                rows = cur.fetchmany(batch)
                if not rows:
                    break
                yield [dict(zip(names, r)) for r in rows]
        except pyodbc.Error as e:
            raise _err(e, "reading") from e
        finally:
            with contextlib.suppress(Exception):
                c.rollback()
            c.close()

    def query_columns(self, sql, params):
        import pyodbc
        q, values = to_qmark(f"SELECT * FROM {self.subquery_alias(sql, 'udi_q')} WHERE 1 = 0", params or {})  # nosec B608 - identifiers from the catalogue, quoted; values bound; user SQL already passed check_read_only
        c = self._connect(readonly=True)
        try:
            cur = c.cursor()
            cur.execute(q, values)
            return [Col(name=d[0], family=_family_from_dbapi(d[1]), nullable=bool(d[6]) if len(d) > 6 and d[6] is not None else True) for d in cur.description]
        except pyodbc.Error as e:
            raise ConnectorError(f"the query cannot be run: {clean_db_message(e)}", "INVALID_QUERY") from e
        finally:
            with contextlib.suppress(Exception):
                c.rollback()
            c.close()

    @contextlib.contextmanager
    def transaction(self):
        import pyodbc
        c = self.conn()
        try:
            yield _OdbcTx(c)
            c.commit()
        except BaseException as e:
            with contextlib.suppress(Exception):
                c.rollback()
            if isinstance(e, pyodbc.Error):
                raise _err(e, "writing") from e
            raise

    def ensure_ledger(self) -> None:
        import pyodbc
        c = self.conn()
        cur = c.cursor()
        if any(r.table_name.lower() == LEDGER for r in cur.tables(table=LEDGER).fetchall()):
            return
        try:
            cur.execute(f"CREATE TABLE {self.quote(LEDGER)} ({self.quote('idem_key')} VARCHAR(250) NOT NULL, {self.quote('object_name')} VARCHAR(200) NOT NULL, "
                        f"PRIMARY KEY ({self.quote('idem_key')}, {self.quote('object_name')}))")
            c.commit()
        except pyodbc.Error as e:
            c.rollback()
            if not any(r.table_name.lower() == LEDGER for r in cur.tables(table=LEDGER).fetchall()):  # someone else created it meanwhile: fine
                raise ConnectorError(f"cannot create the write ledger table {LEDGER} (UDI needs it for exactly-once writes; ask the DBA to create it or grant "
                                     f"CREATE TABLE): {clean_db_message(e)}", "DB_ERROR") from e


class _OdbcTx(Tx):
    def __init__(self, c):
        self.c = c

    def execute(self, sql, params=None):
        q, values = to_qmark(sql, params or {})
        cur = self.c.cursor()
        cur.execute(q, values)
        return cur.rowcount

    def executemany(self, sql, rows):
        if not rows:
            return
        q, _ = to_qmark(sql, rows[0])
        order = [t[1:] for t in re.findall(r":[A-Za-z_][A-Za-z0-9_]*", sql)]  # our own generated statements: binds are simple :v0 names, no literals
        cur = self.c.cursor()
        cur.fast_executemany = False
        cur.executemany(q, [[r[n] for n in order] for r in rows])

    def fetch(self, sql, params=None):
        q, values = to_qmark(sql, params or {})
        cur = self.c.cursor()
        cur.execute(q, values)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    @contextlib.contextmanager
    def savepoint(self):
        yield  # statement-level atomicity of the database (see Tx)


def make_backend(spec: ConnectSpec) -> Backend:
    return OdbcBackend(spec) if spec.kind == "odbc" else SaBackend(spec)

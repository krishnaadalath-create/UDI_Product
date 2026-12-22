"""Database connector: tables, views and SQL queries as sources; tables as targets (insert / upsert / update); keyed reference lookups for the
lookup step and for exists / not-exists validation rules. See docs/DATABASE.md.

SOURCE options      source_type table | view | query (default: query when `query` is given, else table/view by name)
                    query (a single read-only SELECT/WITH; values as :name parameters), params {name: value}
                    columns [..] (table/view), order_by [..] (default: the primary key; REQUIRED for a safe restart of a view or query)
TARGET options      operation insert | upsert | update, key_columns [..] (default: the primary key), on_row_error reject | fail_chunk,
                    replace_all_rows (delete every existing row once, in the same transaction as the first chunk), empty_as_null, date_formats [..]
Writes are exactly-once: the rows AND a ledger row commit in ONE transaction (table udi_write_ledger in the target database)."""
from __future__ import annotations

from typing import Any, Iterator, Optional

from udi.connectors.database import spec as specmod
from udi.connectors.database.backends import Backend, TableInfo, clean_db_message, make_backend
from udi.connectors.database.coerce import Col, Reject, coerce, norm_key
from udi.connectors.database.sqltext import check_params, check_read_only
from udi.sdk import Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema, RecordBatch, WriteResult

LOOKUP_BATCH = 400  # keys per IN (...) list: well under Oracle's 1000-expression limit, also for composite keys expanded to OR-of-AND
OPERATIONS = ("insert", "upsert", "update")


def _list(v: Any) -> list[str]:
    if v in (None, ""):
        return []
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    return [str(x).strip() for x in v if str(x).strip()]


class DatabaseConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        self.settings = dict(config.settings)
        self._backend: Backend | None = None
        self._qcols: dict = {}
        self.warnings: list[str] = []

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="database", can_read=True, can_write=True, schema_discovery=True, pagination=True, bulk=True, upsert=True,
                            transactions=True, idempotency=True, keyed_lookup=True, auth_methods=["basic"], secure_agent_compatible=True)

    # ------------------------------------------------------------------ connection
    def spec(self) -> specmod.ConnectSpec:
        return specmod.build(self.settings)

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        try:
            specmod.build(config.settings)
        except ConnectorError as e:
            return [str(e)]
        return []

    @property
    def backend(self) -> Backend:
        if self._backend is None:
            sp = self.spec()
            specmod.check_destinations(sp)
            self._backend = make_backend(specmod.with_credentials(sp, self.settings))
        return self._backend

    def test_connection(self) -> None:
        self.backend.test()

    def describe(self) -> dict:
        sp = self.spec()
        return {"describe": sp.describe, "dialect": sp.dialect, "kind": sp.kind, "endpoints": sp.endpoints, "unresolved_destination": sp.unresolved or None}

    def close(self) -> None:
        if self._backend is not None:
            self._backend.close()
            self._backend = None

    # ------------------------------------------------------------------ metadata
    def list_objects(self, kind: str | None = None, schema: str | None = None, search: str = "", limit: int = 500) -> list[dict]:
        if kind not in (None, "", "table", "view"):
            raise ConnectorError("kind must be table or view", "INVALID_CONFIG")
        return self.backend.objects(kind or None, schema or None, search or "", max(1, min(int(limit), 2000)))

    def _is_query(self, object_name: str, o: dict) -> bool:
        st = str(o.get("source_type") or "").lower()
        if st and st not in ("table", "view", "query"):
            raise ConnectorError("source_type must be table, view or query", "INVALID_CONFIG")
        return st == "query" or (not st and bool(o.get("query")))

    def _query(self, o: dict) -> tuple[str, dict]:
        sql = check_read_only(str(o.get("query") or ""))
        return sql, check_params(sql, o.get("params"))

    def columns_of(self, object_name: str, options: dict | None = None) -> list[Col]:
        o = dict(options or {})
        if self._is_query(object_name, o):
            sql, params = self._query(o)
            key = (sql, tuple(sorted(params.items())))
            if key in self._qcols:
                return self._qcols[key]
            cols = self.backend.query_columns(sql, params)
            names = [c.name for c in cols]
            dup = sorted({n for n in names if names.count(n) > 1})
            if dup:
                raise ConnectorError(f"the query returns more than one column named {', '.join(dup)}: give them distinct aliases", "INVALID_QUERY")
            if any(c.family == "other" for c in cols):  # the driver did not say (SQLite never does): learn the type from the first row's values
                from udi.connectors.database.backends import family_from_value
                first = next((b[0] for b in self.backend.read(sql, params, 1) if b), None)
                if first:
                    for c in cols:
                        if c.family == "other" and first.get(c.name) is not None:
                            c.family = family_from_value(first[c.name])
            self._qcols[key] = cols
            return cols
        return self.backend.describe(object_name).columns

    def discover_schema(self, object_name, options=None) -> ObjectSchema:
        return ObjectSchema(name=object_name, fields=[FieldSchema(name=c.name, type=c.view()["type"], nullable=c.nullable) for c in self.columns_of(object_name, options)])

    def target_columns(self, object_name: str, options: dict | None = None) -> list[str] | None:
        return [c.name for c in self.backend.describe(object_name).columns]

    # ------------------------------------------------------------------ read
    def _order(self, wanted: list[str], available: list[Col], what: str) -> list[str]:
        out = []
        for w in wanted:
            c = next((x for x in available if x.name == w), None) or next((x for x in available if x.name.lower() == w.lower()), None)
            if not c:
                raise ConnectorError(f"{what} column '{w}' does not exist (available: {', '.join(x.name for x in available)[:300]})", "INVALID_CONFIG")
            out.append(c.name)
        return out

    def source_sql(self, object_name: str, options: dict | None = None) -> tuple[str, dict, list[str]]:
        """-> (sql, params, warnings). Exposed for the API's "test query" and for tests."""
        o, b, warn = dict(options or {}), self.backend, []
        if self._is_query(object_name, o):
            sql, params = self._query(o)
            order = _list(o.get("order_by"))
            if order:
                cols = self.columns_of(object_name, o)
                sql = f"SELECT * FROM {b.subquery_alias(sql, 'udi_q')} ORDER BY " + ", ".join(b.quote(c) for c in self._order(order, cols, "order_by"))  # nosec B608 - identifiers from the catalogue, quoted; values bound; user SQL already passed check_read_only
            else:
                warn.append("no order_by: if a run is interrupted, the restart re-reads the query and may skip or repeat rows unless the query's own "
                            "ORDER BY makes the row order stable")
            return sql, params, warn
        t = b.describe(object_name)
        if str(o.get("source_type") or "").lower() == "table" and t.kind == "view":
            warn.append(f"'{object_name}' is a view")
        cols = self._order(_list(o.get("columns")), t.columns, "columns") if o.get("columns") else [c.name for c in t.columns]
        order = self._order(_list(o.get("order_by")), t.columns, "order_by") if o.get("order_by") else list(t.pk)
        if not order:
            warn.append(f"'{object_name}' has no primary key and no order_by: a restarted run may skip or repeat rows; set order_by to unique column(s)")
        sql = "SELECT " + ", ".join(b.quote(c) for c in cols) + " FROM " + b.qualified(t) + (" ORDER BY " + ", ".join(b.quote(c) for c in order) if order else "")  # nosec B608 - identifiers from the catalogue, quoted; values bound; user SQL already passed check_read_only
        return sql, {}, warn

    def read(self, object_name, *, batch_size, cursor=None, options=None) -> Iterator[RecordBatch]:
        sql, params, self.warnings = self.source_sql(object_name, options)
        skip, pos = int(cursor or 0), 0
        buf: list[dict] = []
        for rows in self.backend.read(sql, params, max(100, min(batch_size, 10_000))):
            for r in rows:
                pos += 1
                if pos <= skip:
                    continue
                buf.append(r)
                if len(buf) >= batch_size:
                    yield RecordBatch(records=buf, next_cursor=str(pos))
                    buf = []
        if buf:
            yield RecordBatch(records=buf)

    # ------------------------------------------------------------------ keyed lookups (reference data)
    def _ref_base(self, object_name: str, o: dict) -> tuple[str, dict, list[Col]]:
        b = self.backend
        if self._is_query(object_name, o):
            sql, params = self._query(o)
            return b.subquery_alias(sql, "udi_r"), params, self.columns_of(object_name, o)
        t = b.describe(object_name)
        return b.qualified(t), {}, t.columns

    def lookup_key_families(self, object_name: str, options: dict | None, key_columns: list[str]) -> list[str]:
        _, _, cols = self._ref_base(object_name, dict(options or {}))
        names = self._order(key_columns, cols, "reference key")
        by = {c.name: c for c in cols}
        return [by[n].family for n in names]

    def lookup(self, object_name: str, options: dict | None, key_columns: list[str], keys: list[tuple], columns: list[str] | None = None) -> list[dict]:
        """Rows of the reference whose key columns equal one of `keys` (raw values from the main records; converted to the reference column types first,
        a value that cannot be converted simply matches nothing). Columns: `columns` + the key columns, or all."""
        o = dict(options or {})
        base, params, cols = self._ref_base(object_name, o)
        b = self.backend
        knames = self._order(key_columns, cols, "reference key")
        by = {c.name: c for c in cols}
        want = self._order(columns, cols, "reference") if columns else [c.name for c in cols]
        sel = list(dict.fromkeys(want + knames))
        typed: list[tuple] = []
        seen: set = set()
        for k in keys:
            try:
                tk = tuple(coerce(Col(name=n, family=by[n].family, nullable=True), v) for n, v in zip(knames, k))
            except Reject:
                continue
            if any(v is None for v in tk):
                continue
            nk = tuple(norm_key(v, by[n].family) for n, v in zip(knames, tk))
            if nk not in seen:
                seen.add(nk)
                typed.append(tk)
        out: list[dict] = []
        for i in range(0, len(typed), LOOKUP_BATCH):
            part = typed[i:i + LOOKUP_BATCH]
            p = dict(params)
            if len(knames) == 1:
                binds = []
                for j, (v,) in enumerate(part):
                    p[f"k{j}"] = b.adapt(v)
                    binds.append(f":k{j}")
                where = f"{b.quote(knames[0])} IN ({', '.join(binds)})"
            else:
                ors = []
                for j, tk in enumerate(part):
                    ands = []
                    for m, (n, v) in enumerate(zip(knames, tk)):
                        p[f"k{j}_{m}"] = b.adapt(v)
                        ands.append(f"{b.quote(n)} = :k{j}_{m}")
                    ors.append("(" + " AND ".join(ands) + ")")
                where = " OR ".join(ors)
            sql = "SELECT " + ", ".join(b.quote(c) for c in sel) + f" FROM {base} WHERE {where}"
            for rows in b.read(sql, p, 1000):
                out.extend(rows)
        return out

    # ------------------------------------------------------------------ write
    def _target(self, object_name: str) -> TableInfo:
        t = self.backend.describe(object_name)
        if t.kind != "table":
            raise ConnectorError(f"'{object_name}' is a view: a target must be a table", "INVALID_CONFIG")
        return t

    def prepare_write(self, object_name: str) -> None:
        self._target(object_name)
        self.backend.ensure_ledger()
        self._ledger_ready = True

    def _ledger_hit(self, tx, key: str, object_name: str) -> bool:
        b = self.backend
        return bool(tx.fetch(f"SELECT {b.quote('idem_key')} FROM {b.quote('udi_write_ledger')} WHERE {b.quote('idem_key')} = :k AND {b.quote('object_name')} = :o",  # nosec B608 - identifiers from the catalogue, quoted; values bound; user SQL already passed check_read_only
                             {"k": key, "o": object_name[:200]}))

    def _ledger_add(self, tx, key: str, object_name: str) -> None:
        b = self.backend
        tx.execute(f"INSERT INTO {b.quote('udi_write_ledger')} ({b.quote('idem_key')}, {b.quote('object_name')}) VALUES (:k, :o)", {"k": key, "o": object_name[:200]})  # nosec B608 - identifiers from the catalogue, quoted; values bound; user SQL already passed check_read_only

    def reconcile(self, object_name: str, idempotency_key: str) -> Optional[bool]:
        self.backend.ensure_ledger()
        with self.backend.transaction() as tx:
            return self._ledger_hit(tx, idempotency_key, object_name)  # atomic ledger: absent means definitively not applied

    def _settings(self, o: dict, t: TableInfo) -> dict:
        op = str(o.get("operation") or "insert").lower()
        if op not in OPERATIONS:
            raise ConnectorError(f"operation must be one of {', '.join(OPERATIONS)}", "INVALID_CONFIG")
        keys = self._order(_list(o.get("key_columns")), t.columns, "key") if o.get("key_columns") else list(t.pk)
        if op in ("upsert", "update") and not keys:
            raise ConnectorError(f"operation '{op}' needs key_columns (the table has no primary key to default to)", "INVALID_CONFIG")
        on_err = str(o.get("on_row_error") or "reject").lower()
        if on_err not in ("reject", "fail_chunk"):
            raise ConnectorError("on_row_error must be reject or fail_chunk", "INVALID_CONFIG")
        return {"op": op, "keys": keys, "on_err": on_err, "empty_as_null": o.get("empty_as_null", True) is not False,
                "date_formats": tuple(_list(o.get("date_formats"))), "replace": bool(o.get("replace_all_rows")), "first": bool(o.get("first_chunk"))}

    def _coerce_rows(self, records: list[dict], t: TableInfo, cfg: dict) -> tuple[list[tuple[int, dict]], list[dict]]:
        by_lower = {c.name.lower(): c for c in t.columns}
        good, rejected = [], []
        for i, r in enumerate(records):
            row, problem = {}, None
            try:
                for k, v in r.items():
                    c = by_lower.get(str(k).lower())
                    if c is not None:
                        row[c.name] = coerce(c, v, empty_as_null=cfg["empty_as_null"], date_formats=cfg["date_formats"])
                if cfg["op"] == "insert":  # NOT NULL columns without a default that the record does not provide at all
                    for c in t.columns:
                        if c.name not in row and not c.nullable and not c.has_default and c.name not in t.pk:
                            raise Reject(c.name, "NOT_NULL", f"{c.name} is required (the column does not accept empty values)")
                for k in cfg["keys"]:
                    if cfg["op"] != "insert" and row.get(k) is None:
                        raise Reject(k, "MISSING_KEY", f"key column {k} has no value")
            except Reject as e:
                problem = e
            if problem:
                rejected.append({"index": i, "field": problem.field, "code": problem.code, "message": problem.message})
            elif row:
                good.append((i, row))
            else:
                rejected.append({"index": i, "field": None, "code": "NO_COLUMNS", "message": "the record has no field matching a column of the target table"})
        return good, rejected

    def _stmts(self, t: TableInfo, cols: list[str], keys: list[str], kind: str) -> str:
        b, tq = self.backend, self.backend.qualified(t)
        if kind == "insert":
            return f"INSERT INTO {tq} (" + ", ".join(b.quote(c) for c in cols) + ") VALUES (" + ", ".join(f":v{i}" for i in range(len(cols))) + ")"
        sets = [c for c in cols if c not in keys]
        set_sql = ", ".join(f"{b.quote(c)} = :v{cols.index(c)}" for c in sets) if sets else f"{b.quote(keys[0])} = {b.quote(keys[0])}"
        return f"UPDATE {tq} SET {set_sql} WHERE " + " AND ".join(f"{b.quote(k)} = :v{cols.index(k)}" for k in keys)  # nosec B608 - identifiers from the catalogue, quoted; values bound; user SQL already passed check_read_only

    def _existing(self, tx, t: TableInfo, keys: list[str], rows: list[dict]) -> set:
        b = self.backend
        fam = {c.name: c.family for c in t.columns}
        found: set = set()
        tuples = list({tuple(norm_key(r[k], fam[k]) for k in keys): tuple(r[k] for k in keys) for r in rows}.values())
        for i in range(0, len(tuples), LOOKUP_BATCH):
            part, p = tuples[i:i + LOOKUP_BATCH], {}
            if len(keys) == 1:
                for j, (v,) in enumerate(part):
                    p[f"k{j}"] = b.adapt(v)
                where = f"{b.quote(keys[0])} IN (" + ", ".join(f":k{j}" for j in range(len(part))) + ")"
            else:
                ors = []
                for j, tk in enumerate(part):
                    for m, v in enumerate(tk):
                        p[f"k{j}_{m}"] = b.adapt(v)
                    ors.append("(" + " AND ".join(f"{b.quote(k)} = :k{j}_{m}" for m, k in enumerate(keys)) + ")")
                where = " OR ".join(ors)
            for r in tx.fetch("SELECT " + ", ".join(b.quote(k) for k in keys) + f" FROM {b.qualified(t)} WHERE {where}", p):
                found.add(tuple(norm_key(r[k] if k in r else next(v for kk, v in r.items() if kk.lower() == k.lower()), fam[k]) for k in keys))
        return found

    def _apply(self, tx, t: TableInfo, cfg: dict, good: list[tuple[int, dict]], row_mode: bool) -> tuple[int, list[dict]]:
        """Run the chunk's statements. row_mode=False: one executemany per statement shape (fast). row_mode=True: one statement per row, each isolated,
        so a row the database refuses is rejected and the others are written."""
        fam = {c.name: c.family for c in t.columns}
        ad = self.backend.adapt
        keys, rejected, written = cfg["keys"], [], 0
        plan: list[tuple[str, int, dict]] = []  # (insert|update, index, row)
        if cfg["op"] == "insert":
            plan = [("insert", i, r) for i, r in good]
        else:
            existing = self._existing(tx, t, keys, [r for _, r in good])
            inserted: set = set()
            for i, r in good:
                nk = tuple(norm_key(r[k], fam[k]) for k in keys)
                if nk in existing or nk in inserted:
                    plan.append(("update", i, r))
                elif cfg["op"] == "upsert":
                    plan.append(("insert", i, r))
                    inserted.add(nk)
                else:
                    rejected.append({"index": i, "field": keys[0], "code": "NO_MATCHING_ROW", "message": "no existing row has this key (operation is update)"})
        if not row_mode:
            groups: dict[tuple, list[tuple[int, dict]]] = {}
            for kind, i, r in plan:
                groups.setdefault((kind, tuple(r)), []).append((i, r))
            # inserts BEFORE updates: a key that appears twice in one chunk is inserted by its first row and updated by the later ones
            for (kind, cols), items in sorted(groups.items(), key=lambda kv: kv[0][0] != "insert"):
                tx.executemany(self._stmts(t, list(cols), keys, kind), [{f"v{j}": ad(r[c]) for j, c in enumerate(cols)} for _, r in items])
                written += len(items)
            return written, rejected
        for kind, i, r in plan:
            cols = list(r)
            try:
                with tx.savepoint():
                    tx.execute(self._stmts(t, cols, keys, kind), {f"v{j}": ad(r[c]) for j, c in enumerate(cols)})
                written += 1
            except ConnectorError:
                raise
            except Exception as e:  # noqa: BLE001 - classify: a lost connection is retryable, a refused row is a reject
                name = type(getattr(e, "orig", None) or e).__name__
                if name not in ("IntegrityError", "DataError"):  # a lost connection is retryable; permissions etc. fail the chunk; only refused VALUES are rejects
                    retry = name in ("OperationalError", "InterfaceError")
                    raise ConnectorError(f"write failed: {clean_db_message(e)}", "WRITE_FAILED" if retry else "WRITE_REJECTED", retry) from e
                rejected.append({"index": i, "field": None, "code": "DB_REJECTED", "message": clean_db_message(e)})
        return written, rejected

    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        o = dict(options or {})
        t = self._target(object_name)
        if not getattr(self, "_ledger_ready", False):  # normally done by prepare_write; a direct caller must get exactly-once too
            self.backend.ensure_ledger()
            self._ledger_ready = True
        cfg = self._settings(o, t)
        good, rejected = self._coerce_rows(records, t, cfg)
        if cfg["on_err"] == "fail_chunk" and rejected:
            r = rejected[0]
            raise ConnectorError(f"write rejected (on_row_error=fail_chunk): record {r['index'] + 1}: {r['message']}", "WRITE_REJECTED")

        def attempt(row_mode: bool) -> WriteResult | tuple[int, list[dict]]:
            with self.backend.transaction() as tx:
                if self._ledger_hit(tx, idempotency_key, object_name):
                    return WriteResult(written=0, skipped_duplicate=True)
                if cfg["replace"] and cfg["first"]:
                    tx.execute(f"DELETE FROM {self.backend.qualified(t)}")  # nosec B608 - identifiers from the catalogue, quoted; values bound; user SQL already passed check_read_only
                res = self._apply(tx, t, cfg, good, row_mode)
                self._ledger_add(tx, idempotency_key, object_name)
                return res

        try:
            res = attempt(False)
        except ConnectorError as e:
            if e.retryable:
                raise
            if e.code != "DB_ROW_ERROR" or cfg["on_err"] == "fail_chunk":  # permissions, missing objects, ...: not something a row can be blamed for
                raise ConnectorError(f"write rejected: {e}", "WRITE_REJECTED") from e
            res = attempt(True)  # the database refused a VALUE in the batch: redo the chunk row by row, rejecting only the refused rows
        if isinstance(res, WriteResult):
            return res
        written, more = res
        return WriteResult(written=written, rejected=sorted(rejected + more, key=lambda x: x["index"]))

    def finalize_write(self, object_name: str, *, options: dict | None = None) -> None:
        """replace_all_rows with an EMPTY source: no chunk was written, so the table was never emptied. Do it now, once (a ledger marker makes it idempotent)."""
        o = dict(options or {})
        if not o.get("replace_all_rows") or not o.get("run_id"):
            return
        t = self._target(object_name)
        first, marker = f"{o['run_id']}:{o['target_id']}:0", f"{o['run_id']}:{o['target_id']}:empty"
        with self.backend.transaction() as tx:
            if self._ledger_hit(tx, first, object_name) or self._ledger_hit(tx, marker, object_name):
                return
            tx.execute(f"DELETE FROM {self.backend.qualified(t)}")  # nosec B608 - identifiers from the catalogue, quoted; values bound; user SQL already passed check_read_only
            self._ledger_add(tx, marker, object_name)

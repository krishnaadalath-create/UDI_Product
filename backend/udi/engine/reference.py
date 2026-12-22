"""Reference data for lookups and exists / not-exists validation rules, read straight from a connection (no extra source node needed).

  spec = {"connection": "erp_db", "object": "HR.DEPARTMENTS"}                                   a table or view
         {"connection": "erp_db", "object": "active_customers", "options": {"query": "SELECT ...", "params": {...}}}   a SQL query
         {"connection": "files", "object": "countries.csv"}                                    a file (or any readable connection)
  + "key_columns": [...]  the reference columns matched against the record's fields, in the same order

Database references answer per batch of records ("which of THESE keys exist?"), so a reference table of millions of rows is never loaded. Anything else
(files, APIs, a database reached through a Secure Agent from the control plane) is read ONCE per run into memory, up to `max_rows` (default 200,000), and refused
beyond that rather than silently truncated.

Key comparison follows the reference column's type: "42" matches 42 for a numeric column, "007" stays "007" for a text column (see coerce.norm_key)."""
from __future__ import annotations

from udi.connectors.database.coerce import norm_key
from udi.sdk import ConnectorError, ConnectorRegistry

DEFAULT_MAX_ROWS = 200_000


class Reference:
    def __init__(self, registry: ConnectorRegistry, spec: dict, opened: list, label: str):
        self.spec, self.label = dict(spec or {}), label
        if not self.spec.get("connection") or not self.spec.get("object"):
            raise ConnectorError(f"{label}: the reference needs a connection and an object (table, view, query name or file)", "INVALID_CONFIG")
        self.key_columns = [str(k) for k in (self.spec.get("key_columns") or [])]
        if not self.key_columns:
            raise ConnectorError(f"{label}: the reference needs key_columns", "INVALID_CONFIG")
        self.conn = registry.open(self.spec["connection"])
        opened.append(self.conn)
        self.options = dict(self.spec.get("options") or {})
        self.keyed = callable(getattr(self.conn, "lookup", None)) and self.spec.get("cache") != "all"
        self.families: list[str | None] = [None] * len(self.key_columns)
        self._index: dict[tuple, list[dict]] | None = None
        self._cache: dict[tuple, list[dict]] = {}
        self.queries = 0
        if callable(getattr(self.conn, "lookup_key_families", None)):
            self.families = self.conn.lookup_key_families(self.spec["object"], self.options, self.key_columns)

    def norm(self, values: tuple) -> tuple | None:
        if any(v is None or v == "" for v in values):
            return None
        return tuple(norm_key(v, f) for v, f in zip(values, self.families))

    def _load_all(self) -> None:
        limit = int(self.spec.get("max_rows") or DEFAULT_MAX_ROWS)
        idx: dict[tuple, list[dict]] = {}
        n = 0
        for b in self.conn.read(self.spec["object"], batch_size=5000, options=self.options):
            for r in b.records:
                n += 1
                if n > limit:
                    raise ConnectorError(f"{self.label}: the reference has more than {limit:,} rows; use a database table/view/query (answered per batch) "
                                         "or raise max_rows", "REFERENCE_TOO_LARGE")
                try:
                    vals = tuple(r[k] if k in r else next(v for kk, v in r.items() if kk.lower() == k.lower()) for k in self.key_columns)
                except StopIteration as e:
                    raise ConnectorError(f"{self.label}: the reference has no column {[k for k in self.key_columns if k not in r]}", "INVALID_CONFIG") from e
                nk = self.norm(vals)
                if nk is not None:
                    idx.setdefault(nk, []).append(r)
        self._index = idx

    def rows_for(self, keys: list[tuple]) -> dict[tuple, list[dict]]:
        """{normalised key: [reference rows]} for the given raw key tuples (missing keys are absent)."""
        wanted = {}
        for k in keys:
            nk = self.norm(k)
            if nk is not None:
                wanted.setdefault(nk, k)
        if not self.keyed:
            if self._index is None:
                self._load_all()
            return {nk: self._index[nk] for nk in wanted if nk in self._index}
        todo = [raw for nk, raw in wanted.items() if nk not in self._cache]
        if todo:
            self.queries += 1
            found: dict[tuple, list[dict]] = {}
            for r in self.conn.lookup(self.spec["object"], self.options, self.key_columns, todo, self.spec.get("columns")):
                vals = tuple(r.get(k, next((v for kk, v in r.items() if kk.lower() == k.lower()), None)) for k in self.key_columns)
                nk = self.norm(vals)
                if nk is not None:
                    found.setdefault(nk, []).append(r)
            for raw in todo:
                nk = self.norm(raw)
                self._cache[nk] = found.get(nk, [])
        result = {nk: self._cache[nk] for nk in wanted if self._cache.get(nk)}  # BEFORE any trimming, so this batch never sees a false miss
        if len(self._cache) > 200_000:  # bound memory on very long runs: forget old answers (re-asked from the database if needed)
            self._cache = dict(list(self._cache.items())[-50_000:])
        return result


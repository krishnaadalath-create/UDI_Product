"""CSV file connector (local directory). Streaming read; idempotent, reconcilable write."""
from __future__ import annotations

import csv
import os
from pathlib import Path
from typing import Iterator, Optional

from udi.connectors.files_common import list_files
from udi.sdk import (Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema,
                     ObjectSchema, RecordBatch, WriteResult)


class CsvConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        self.base = Path(config.settings.get("base_dir", "")).resolve()

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="csv", can_read=True, can_write=True, schema_discovery=True,
                            pagination=True, bulk=True, idempotency=True, secure_agent_compatible=True)

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        d = config.settings.get("base_dir")
        return [] if d else ["base_dir is required"]

    def test_connection(self) -> None:
        if not self.base.is_dir():
            raise ConnectorError(f"base_dir not found: {self.base}", "NOT_FOUND")

    def _path(self, name: str) -> Path:
        p = (self.base / name).resolve()
        if self.base != p and self.base not in p.parents:  # path traversal guard
            raise ConnectorError("path escapes base_dir", "FORBIDDEN")
        return p

    @staticmethod
    def _infer(values: list[str]) -> str:
        vals = [v for v in values if v not in ("", None)]
        if not vals:
            return "string"
        for typ, fn in (("integer", int), ("number", float)):
            try:
                for v in vals:
                    fn(v)
                return typ
            except ValueError:
                continue
        return "string"

    def _existing(self, name: str) -> Path:
        p = self._path(name)
        if not p.is_file():
            raise ConnectorError(f"file not found: {name}", "NOT_FOUND")
        return p

    def list_objects(self, kind=None, schema=None, search="", limit=500) -> list[dict]:
        """Files in base_dir for the designer's drop-down."""
        return list_files(self.base, (".csv", ".tsv", ".txt"), kind, search, max(1, min(int(limit), 2000)))

    def discover_schema(self, object_name: str, options: dict | None = None) -> ObjectSchema:
        p = self._existing(object_name)
        with p.open(newline="", encoding="utf-8-sig") as f:
            r = csv.DictReader(f, delimiter=(options or {}).get("delimiter", ","))
            if r.fieldnames is None:
                raise ConnectorError("empty file", "EMPTY")
            if len(set(r.fieldnames)) != len(r.fieldnames):
                raise ConnectorError("duplicate headers", "DUPLICATE_HEADER")
            sample = [row for _, row in zip(range(200), r)]
        return ObjectSchema(name=object_name, fields=[
            FieldSchema(name=n, type=self._infer([row.get(n) for row in sample])) for n in r.fieldnames])

    def read(self, object_name, *, batch_size, cursor=None, options=None) -> Iterator[RecordBatch]:
        p = self._existing(object_name)
        skip = int(cursor) if cursor else 0
        pos = 0
        with p.open(newline="", encoding="utf-8-sig") as f:
            r = csv.DictReader(f, delimiter=(options or {}).get("delimiter", ","))
            buf: list[dict] = []
            for row in r:
                pos += 1
                if pos <= skip:
                    continue
                buf.append(dict(row))
                if len(buf) >= batch_size:
                    yield RecordBatch(records=buf, next_cursor=str(pos))
                    buf = []
            if buf:
                yield RecordBatch(records=buf, next_cursor=None)

    # ---- write with a BEGIN/DONE ledger so uncertain outcomes can be reconciled ----
    def _ledger(self, object_name: str) -> Path:
        return self._path(object_name + ".ledger")

    def _ledger_state(self, object_name: str, key: str) -> tuple[Optional[str], Optional[int]]:
        lp = self._ledger(object_name)
        state, offset = None, None
        if lp.exists():
            for line in lp.read_text(encoding="utf-8").splitlines():
                parts = line.split("\t")
                if len(parts) >= 2 and parts[1] == key:
                    state = parts[0]
                    offset = int(parts[2]) if len(parts) > 2 else offset
        return state, offset

    def reconcile(self, object_name: str, idempotency_key: str) -> Optional[bool]:
        state, offset = self._ledger_state(object_name, idempotency_key)
        if state == "DONE":
            return True
        if state == "BEGIN":  # crashed mid-write: roll file back to pre-write offset
            with self._path(object_name).open("r+b") as f:
                f.truncate(offset or 0)
            with self._ledger(object_name).open("a", encoding="utf-8") as f:
                f.write(f"ABORT\t{idempotency_key}\n")
            return False
        return False

    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        options = options or {}
        p = self._path(object_name)
        state, _ = self._ledger_state(object_name, idempotency_key)
        if state == "DONE":
            return WriteResult(written=0, skipped_duplicate=True)
        if state == "BEGIN":
            self.reconcile(object_name, idempotency_key)
        columns = options.get("columns")
        if not columns:
            if p.exists() and p.stat().st_size:
                with p.open(newline="", encoding="utf-8") as f:
                    columns = next(csv.reader(f))
            else:
                columns = list(records[0].keys()) if records else []
        # overwrite: only a run's FIRST chunk truncates (resumes never re-truncate; chunk 0 is skipped via its
        # DONE ledger entry). append: never truncates.
        is_new = not p.exists() or p.stat().st_size == 0 or (
            options.get("mode", "overwrite") == "overwrite" and bool(options.get("first_chunk")))
        offset = 0 if is_new else p.stat().st_size
        with self._ledger(object_name).open("a", encoding="utf-8") as lg:
            lg.write(f"BEGIN\t{idempotency_key}\t{offset}\n")
            lg.flush(); os.fsync(lg.fileno())
        try:
            with p.open("w" if is_new else "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
                if is_new:
                    w.writeheader()
                for rec in records:
                    w.writerow({c: ("" if rec.get(c) is None else rec.get(c)) for c in columns})
                f.flush(); os.fsync(f.fileno())
        except Exception:
            self.reconcile(object_name, idempotency_key)
            raise
        with self._ledger(object_name).open("a", encoding="utf-8") as lg:
            lg.write(f"DONE\t{idempotency_key}\n")
            lg.flush(); os.fsync(lg.fileno())
        return WriteResult(written=len(records))

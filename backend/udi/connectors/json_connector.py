"""JSON connector. `.jsonl` streams line by line. `.json` (array of objects) is loaded whole and is
therefore size-limited (max_bytes, default 50 MB) - use JSONL for large data."""
import json
from pathlib import Path
from typing import Iterator

from udi.connectors.files_common import list_files, resolve_existing as resolve, schema_from_rows, validate_base
from udi.sdk import Capabilities, ConnectionConfig, Connector, ConnectorError, RecordBatch


class JsonConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        self.base = Path(config.settings.get("base_dir", "")).resolve()
        self.max_bytes = int(config.settings.get("max_bytes", 50_000_000))

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="json", can_read=True, schema_discovery=True, pagination=True,
                            secure_agent_compatible=True)

    def validate_config(self, config):
        return validate_base(config)

    def test_connection(self) -> None:
        if not self.base.is_dir():
            raise ConnectorError(f"base_dir not found: {self.base}", "NOT_FOUND")

    def _iter(self, name: str) -> Iterator[dict]:
        p = resolve(self.base, name)
        if p.suffix == ".jsonl":
            with p.open(encoding="utf-8") as f:
                for i, line in enumerate(f, 1):
                    if line.strip():
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError as e:
                            raise ConnectorError(f"line {i}: {e.msg}", "BAD_JSON") from e
                        yield _flat(obj)
            return
        if p.stat().st_size > self.max_bytes:
            raise ConnectorError("file too large for .json; use .jsonl", "TOO_LARGE")
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as e:
            raise ConnectorError(f"invalid JSON: {e.msg}", "BAD_JSON") from e
        if not isinstance(data, list):
            raise ConnectorError("top-level JSON must be an array of objects", "BAD_SHAPE")
        for o in data:
            yield _flat(o)

    def list_objects(self, kind=None, schema=None, search="", limit=500) -> list[dict]:
        """Files in base_dir for the designer's drop-down."""
        return list_files(self.base, (".json", ".jsonl", ".ndjson"), kind, search, max(1, min(int(limit), 2000)))

    def discover_schema(self, object_name, options=None):
        rows, cols = [], []
        for _, r in zip(range(200), self._iter(object_name)):
            rows.append(r)
            cols += [c for c in r if c not in cols]
        return schema_from_rows(object_name, cols, rows)

    def read(self, object_name, *, batch_size, cursor=None, options=None):
        skip, pos, buf = int(cursor or 0), 0, []
        for r in self._iter(object_name):
            pos += 1
            if pos <= skip:
                continue
            buf.append(r)
            if len(buf) >= batch_size:
                yield RecordBatch(records=buf, next_cursor=str(pos))
                buf = []
        if buf:
            yield RecordBatch(records=buf)


def _flat(obj, prefix: str = "") -> dict:
    """Flatten nested objects to dotted keys (a.b); lists are kept as JSON strings."""
    if not isinstance(obj, dict):
        raise ConnectorError("records must be JSON objects", "BAD_SHAPE")
    out = {}
    for k, v in obj.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flat(v, key + "_"))
        elif isinstance(v, list):
            out[key] = json.dumps(v)
        else:
            out[key] = v
    return out

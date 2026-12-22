"""Excel (.xlsx) reader using openpyxl read-only streaming mode. Options: sheet (name), header_row (1)."""
from pathlib import Path

from udi.connectors.files_common import list_files, resolve_existing as resolve, schema_from_rows, validate_base
from udi.sdk import Capabilities, ConnectionConfig, Connector, ConnectorError, RecordBatch


class ExcelConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        self.base = Path(config.settings.get("base_dir", "")).resolve()

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="excel", can_read=True, schema_discovery=True, pagination=True,
                            secure_agent_compatible=True)

    def validate_config(self, config):
        return validate_base(config)

    def test_connection(self) -> None:
        if not self.base.is_dir():
            raise ConnectorError(f"base_dir not found: {self.base}", "NOT_FOUND")

    def _rows(self, name: str, options: dict | None):
        from openpyxl import load_workbook
        opts = options or {}
        p = resolve(self.base, name)
        try:
            wb = load_workbook(p, read_only=True, data_only=True)
        except Exception as e:  # noqa: BLE001 - corrupt/unsupported file
            raise ConnectorError(f"cannot open workbook: {e}", "BAD_FILE") from e
        try:
            sheet = opts.get("sheet")
            if sheet and sheet not in wb.sheetnames:
                raise ConnectorError(f"sheet '{sheet}' not found; have {wb.sheetnames}", "NO_SHEET")
            ws = wb[sheet] if sheet else wb.worksheets[0]
            it = ws.iter_rows(values_only=True)
            for _ in range(int(opts.get("header_row", 1)) - 1):
                next(it, None)
            header = next(it, None)
            if not header:
                raise ConnectorError("empty sheet", "EMPTY")
            cols = [str(h).strip() if h is not None else f"column_{i + 1}" for i, h in enumerate(header)]
            yield cols
            for row in it:
                if all(v is None for v in row):
                    continue
                yield dict(zip(cols, row))
        finally:
            wb.close()

    def list_objects(self, kind=None, schema=None, search="", limit=500) -> list[dict]:
        """Files in base_dir for the designer's drop-down."""
        return list_files(self.base, (".xlsx", ".xlsm"), kind, search, max(1, min(int(limit), 2000)))

    def discover_schema(self, object_name, options=None):
        g = self._rows(object_name, options)
        cols = next(g)
        rows = [r for _, r in zip(range(200), g)]
        return schema_from_rows(object_name, cols, rows)

    def read(self, object_name, *, batch_size, cursor=None, options=None):
        g = self._rows(object_name, options)
        next(g)
        skip, pos, buf = int(cursor or 0), 0, []
        for r in g:
            pos += 1
            if pos <= skip:
                continue
            buf.append(r)
            if len(buf) >= batch_size:
                yield RecordBatch(records=buf, next_cursor=str(pos))
                buf = []
        if buf:
            yield RecordBatch(records=buf)

"""Format detection for uploaded files. Pure functions over a path: nothing here touches the database or the network.

Detection works on a bounded SAMPLE (first MiB / first rows), so a multi-gigabyte file costs the same to describe as a small one; the full pass
only counts rows (streaming) and is skipped, with an estimate, above COUNT_LIMIT_BYTES. Every guess is reported with the evidence needed to
override it (encoding, delimiter, header, sheet, record path) and warnings where the guess is shaky. Nothing is executed or evaluated."""
from __future__ import annotations

import codecs
import csv
import io
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterator

SAMPLE_BYTES = 1 << 20
SAMPLE_ROWS = 2000
COUNT_LIMIT_BYTES = 256 << 20
JSON_ARRAY_LIMIT_BYTES = 64 << 20  # a plain JSON array must be parsed whole; bigger inputs should be JSON Lines
DEFAULT_NULL_TOKENS = ("", "NULL", "null", "N/A", "n/a", "#N/A")  # deliberately NOT "NA" or "None": real values in too many data sets
_NUM = re.compile(r"^[+-]?\d+$")
_FLT = re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")
_BOOL = {"true", "false", "yes", "no"}


class DetectError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class Detection:
    file_type: str
    encoding: str | None = None
    bom: bool = False
    delimiter: str | None = None
    has_header: bool | None = None
    header_confidence: str | None = None
    sheet: str | None = None
    sheets: list[dict] = field(default_factory=list)
    record_path: str | None = None
    columns: list[dict] = field(default_factory=list)
    row_count: int | None = None
    row_count_exact: bool = False
    null_tokens: list[str] = field(default_factory=lambda: list(DEFAULT_NULL_TOKENS))
    warnings: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # duplicate / empty headers: the file cannot be used until fixed or overridden

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("file_type", "encoding", "bom", "delimiter", "has_header", "header_confidence", "sheet", "sheets", "record_path",
                                               "columns", "row_count", "row_count_exact", "null_tokens", "warnings", "problems")}


# ------------------------------------------------------------------------------------------------ encoding
def detect_encoding(sample: bytes) -> tuple[str, bool, str | None]:
    """-> (python codec, had BOM, warning). BOMs are trusted; otherwise strict UTF-8, else Windows-1252 (the usual legacy Excel export)."""
    if sample.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig", True, None
    if sample.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return "utf-32", True, None
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16", True, None
    try:  # an incremental decoder accepts a character cut off at the END of the sample, but still rejects bytes that are invalid anywhere else
        codecs.getincrementaldecoder("utf-8")().decode(sample, final=False)
        return "utf-8", False, None
    except UnicodeDecodeError:
        pass
    if b"\x00" in sample[:4096]:
        raise DetectError("BINARY", "the file contains NUL bytes and is not a text file")
    try:
        sample.decode("cp1252")
        return "cp1252", False, "not valid UTF-8: assumed Windows-1252 (Western European). Choose the encoding yourself if accents look wrong."
    except UnicodeDecodeError:
        return "latin-1", False, "not valid UTF-8 or Windows-1252: read as Latin-1, which never fails but may show the wrong characters"


# ------------------------------------------------------------------------------------------------ csv: delimiter, header, types
def detect_delimiter(text: str) -> tuple[str, str | None]:
    lines = [ln for ln in text.splitlines() if ln.strip()][:60]
    if not lines:
        raise DetectError("EMPTY", "the file is empty")
    best, best_score, warn = ",", -1.0, None
    for d in (",", ";", "\t", "|"):
        counts = [len(r) for r in csv.reader(lines, delimiter=d)]
        if not counts:
            continue
        mode = max(set(counts), key=counts.count)
        if mode < 2:
            continue
        consistency = counts.count(mode) / len(counts)
        score = consistency * 10 + min(mode, 20) / 20
        if score > best_score:
            best, best_score = d, score
    if best_score < 0:
        return ",", "no delimiter found: treated as a single column"
    if best_score < 9:
        warn = f"rows have an uneven number of fields with '{best}'; check the delimiter"
    return best, warn


def infer_type(values: list[Any], null_tokens: tuple[str, ...] | list[str] = DEFAULT_NULL_TOKENS) -> tuple[str, bool, int]:
    """-> (type, nullable, null_count). Works for strings (csv/xml) and native Python values (xlsx/json)."""
    toks = set(null_tokens)
    nulls = 0
    vals = []
    for v in values:
        if v is None or (isinstance(v, str) and v.strip() in toks):
            nulls += 1
        else:
            vals.append(v)
    if not vals:
        return "string", True, nulls
    if all(isinstance(v, bool) for v in vals):
        return "boolean", nulls > 0, nulls
    if any(isinstance(v, bool) for v in vals):
        return "string", nulls > 0, nulls
    if all(isinstance(v, int) for v in vals):
        return "integer", nulls > 0, nulls
    if all(isinstance(v, (int, float, Decimal)) for v in vals):
        return "number", nulls > 0, nulls
    if all(isinstance(v, datetime) for v in vals):
        return "datetime", nulls > 0, nulls
    if all(isinstance(v, date) for v in vals):
        return "date", nulls > 0, nulls
    s = [str(v).strip() for v in vals]
    if all(isinstance(v, (dict, list)) for v in vals):
        return "string", nulls > 0, nulls
    kind = "string"
    if all(_NUM.match(x) and not (len(x.lstrip("+-")) > 1 and x.lstrip("+-").startswith("0")) for x in s):
        kind = "integer"  # leading zeros ("00123", zip codes, ids) stay text: converting them destroys data
    elif all(_FLT.match(x) and not (len(x.lstrip("+-")) > 1 and x.lstrip("+-")[0] == "0" and x.lstrip("+-")[1] != ".") for x in s):
        kind = "number"
    elif all(x.lower() in _BOOL for x in s):
        kind = "boolean"
    elif all(_DATE.match(x) for x in s):
        kind = "date"
    elif all(_DATETIME.match(x) for x in s):
        kind = "datetime"
    return kind, nulls > 0, nulls


def detect_header(rows: list[list[str]]) -> tuple[bool, str]:
    """Does the first row name the columns? Evidence: its cells are non-empty, unique, none looks numeric, and the rows below disagree in type."""
    if len(rows) < 2:
        return True, "low"
    first, rest = rows[0], rows[1:]
    numericish = [bool(_FLT.match(c.strip())) for c in first]
    if any(numericish):
        return False, "high" if all(numericish) else "medium"  # numbers in the first row: it is data
    below_numeric = sum(1 for col in range(len(first)) if sum(1 for r in rest[:200] if col < len(r) and _FLT.match(r[col].strip() or "x")) > len(rest[:200]) / 2)
    if below_numeric:
        return True, "high"  # text labels above numbers: a header (even a faulty one with duplicate or empty names, which is reported separately)
    if any(not c.strip() for c in first) or len({c.strip().lower() for c in first}) != len(first):
        return True, "low"
    return True, "medium" if all(re.match(r"^[A-Za-z_][\w \-./()%]*$", c.strip()) for c in first) else "low"


def column_names(first_row: list[Any], has_header: bool, ncols: int) -> tuple[list[str], list[str]]:
    """-> (names, problems). Empty header cells get `column_N`; duplicates are reported (the file needs an override) rather than silently renamed."""
    if not has_header:
        return [f"column_{i + 1}" for i in range(ncols)], []
    names, problems = [], []
    for i, c in enumerate(first_row):
        s = str(c).strip() if c is not None else ""
        names.append(s or f"column_{i + 1}")  # an empty header cell is tolerated: the caller records a warning
    dups = sorted({n for n in names if names.count(n) > 1})
    if dups:
        problems.append("duplicate column names: " + ", ".join(dups))
    return names, problems


def _columns(names: list[str], rows: list[list[Any]], null_tokens) -> list[dict]:
    out = []
    for i, n in enumerate(names):
        t, nullable, nulls = infer_type([r[i] if i < len(r) else None for r in rows], null_tokens)
        out.append({"name": n, "type": t, "nullable": nullable, "null_count": nulls})
    return out


def _read_sample(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read(SAMPLE_BYTES)


def count_rows_csv(path: str, encoding: str, delimiter: str, has_header: bool) -> tuple[int | None, bool]:
    import os
    size = os.path.getsize(path)
    if size > COUNT_LIMIT_BYTES:
        return None, False
    n = 0
    with open(path, newline="", encoding=encoding, errors="replace") as f:
        for row in csv.reader(f, delimiter=delimiter):
            if any(c.strip() for c in row):  # blank lines are not records (the readers skip them too)
                n += 1
    return max(0, n - (1 if has_header else 0)), True


def detect_csv(path: str, overrides: dict | None = None) -> Detection:
    o = overrides or {}
    sample = _read_sample(path)
    if not sample.strip():
        raise DetectError("EMPTY", "the file is empty")
    enc, bom, warn = (o["encoding"], False, None) if o.get("encoding") else detect_encoding(sample)
    d = Detection(file_type="csv", encoding=enc, bom=bom)
    if warn:
        d.warnings.append(warn)
    try:
        text = codecs.getincrementaldecoder(enc)(errors="strict").decode(sample, final=False)
    except LookupError as e:
        raise DetectError("BAD_ENCODING", f"unknown encoding '{enc}'") from e
    except UnicodeDecodeError:
        text = sample.decode(enc, errors="replace")
        d.warnings.append(f"some bytes are not valid {enc}; they were replaced")
    delim, dwarn = (o["delimiter"], None) if o.get("delimiter") else detect_delimiter(text)
    d.delimiter = "\t" if delim in ("\\t", "tab") else delim
    if dwarn:
        d.warnings.append(dwarn)
    rows = [r for r in csv.reader(io.StringIO(text, newline=""), delimiter=d.delimiter)][: SAMPLE_ROWS + 1]
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise DetectError("EMPTY", "the file has no data")
    if o.get("null_tokens") is not None:
        d.null_tokens = list(o["null_tokens"])
    if o.get("has_header") is not None:
        d.has_header, d.header_confidence = bool(o["has_header"]), "set by you"
    else:
        d.has_header, d.header_confidence = detect_header(rows)
        if d.header_confidence == "low":
            d.warnings.append("could not tell for sure whether the first row is a header")
    ncols = max(len(r) for r in rows)
    first = rows[0] + [""] * (ncols - len(rows[0]))
    names, problems = column_names(first, bool(d.has_header), ncols)
    if d.has_header and any(not str(c).strip() for c in rows[0]):
        d.warnings.append("some header cells are empty: those columns are named column_N")
    d.problems = problems
    body = rows[1:] if d.has_header else rows
    ragged = sum(1 for r in body if len(r) != ncols)
    if ragged:
        d.warnings.append(f"{ragged} of the first {len(body)} rows have a different number of fields than the header")
    d.columns = _columns(names, body, d.null_tokens)
    d.row_count, d.row_count_exact = count_rows_csv(path, enc, d.delimiter, bool(d.has_header))
    if d.row_count is None:
        d.warnings.append("the file is large: the row count was not computed")
    return d


# ------------------------------------------------------------------------------------------------ xlsx
def detect_xlsx(path: str, overrides: dict | None = None) -> Detection:
    from openpyxl import load_workbook
    o = overrides or {}
    fh = open(path, "rb")  # a file OBJECT: openpyxl refuses a path that does not end in .xlsx (our temporary copies have no extension)
    try:
        wb = load_workbook(fh, read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001 - corrupt or unsupported
        fh.close()
        raise DetectError("BAD_FILE", f"cannot open the workbook: {type(e).__name__}") from e
    try:
        d = Detection(file_type="xlsx")
        for ws in wb.worksheets:
            d.sheets.append({"name": ws.title, "rows": ws.max_row, "columns": ws.max_column, "state": ws.sheet_state})
        visible = [s for s in d.sheets if s["state"] == "visible"] or d.sheets
        want = o.get("sheet") or (visible[0]["name"] if visible else None)
        if want not in wb.sheetnames:
            raise DetectError("NO_SHEET", f"sheet '{want}' not found; the workbook has {wb.sheetnames}")
        d.sheet = want
        if len(d.sheets) > 1 and not o.get("sheet"):
            d.warnings.append(f"the workbook has {len(d.sheets)} sheets; using '{want}'. Choose another sheet if needed.")
        rows = []
        for r in wb[want].iter_rows(values_only=True):
            if all(v is None or (isinstance(v, str) and not v.strip()) for v in r):
                continue
            rows.append(list(r))
            if len(rows) > SAMPLE_ROWS:
                break
        if not rows:
            raise DetectError("EMPTY", f"sheet '{want}' is empty")
        d.null_tokens = list(o["null_tokens"]) if o.get("null_tokens") is not None else []  # cells are typed: only truly empty cells are null
        if o.get("has_header") is not None:
            d.has_header, d.header_confidence = bool(o["has_header"]), "set by you"
        else:
            d.has_header, d.header_confidence = detect_header([[("" if v is None else str(v)) for v in r] for r in rows])
        ncols = max(len(r) for r in rows)
        first = list(rows[0]) + [None] * (ncols - len(rows[0]))
        names, d.problems = column_names(first, bool(d.has_header), ncols)
        d.columns = _columns(names, rows[1:] if d.has_header else rows, d.null_tokens)
        dims = next((s for s in d.sheets if s["name"] == want), {})
        if dims.get("rows"):
            d.row_count, d.row_count_exact = max(0, dims["rows"] - (1 if d.has_header else 0)), False  # sheet dimensions can include blank trailing rows
        return d
    finally:
        wb.close()
        fh.close()


# ------------------------------------------------------------------------------------------------ json / jsonl
def flatten(obj: Any, prefix: str = "", depth: int = 0, out: dict | None = None) -> dict:
    """Nested objects become dotted columns (up to 3 levels); lists stay as JSON text so no information is lost."""
    out = {} if out is None else out
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict) and depth < 3:
                flatten(v, key, depth + 1, out)
            elif isinstance(v, (dict, list)):
                out[key] = json.dumps(v, ensure_ascii=False)
            else:
                out[key] = v
    return out


def _dig(obj: Any, path: str | None) -> Any:
    for part in [p for p in (path or "").split(".") if p]:
        obj = obj.get(part) if isinstance(obj, dict) else None
    return obj


def iter_json_records(path: str, record_path: str | None, jsonl: bool, encoding: str = "utf-8") -> Iterator[dict]:
    if jsonl:
        with open(path, encoding=encoding, errors="replace") as f:
            for n, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    v = json.loads(line)
                except ValueError as e:
                    raise DetectError("BAD_JSON", f"line {n} is not valid JSON") from e
                yield flatten(v) if isinstance(v, dict) else {"value": v}
        return
    import os
    if os.path.getsize(path) > JSON_ARRAY_LIMIT_BYTES:
        raise DetectError("TOO_LARGE_FOR_JSON", f"a JSON array larger than {JSON_ARRAY_LIMIT_BYTES >> 20} MB cannot be streamed; convert it to JSON Lines (one object per line)")
    with open(path, encoding=encoding) as f:
        try:
            doc = json.load(f)
        except ValueError as e:
            raise DetectError("BAD_JSON", "the file is not valid JSON") from e
    arr = _dig(doc, record_path) if record_path else doc
    if isinstance(arr, dict):
        arr = [arr]
    if not isinstance(arr, list):
        raise DetectError("NO_RECORDS", "no array of records found at the record path")
    for v in arr:
        yield flatten(v) if isinstance(v, dict) else {"value": v}


def _find_array_path(doc: Any) -> str | None:
    if isinstance(doc, list):
        return None
    if isinstance(doc, dict):
        cands = [k for k, v in doc.items() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v[:20])]
        if len(cands) == 1:
            return cands[0]
        for k, v in doc.items():  # one level deeper: {"result": {"items": [...]}}
            if isinstance(v, dict):
                sub = _find_array_path(v)
                if sub:
                    return f"{k}.{sub}"
    return None


def detect_json(path: str, overrides: dict | None = None) -> Detection:
    o = overrides or {}
    sample = _read_sample(path)
    if not sample.strip():
        raise DetectError("EMPTY", "the file is empty")
    enc, bom, warn = (o["encoding"], False, None) if o.get("encoding") else detect_encoding(sample)
    d = Detection(file_type="json", encoding=enc, bom=bom)
    if warn:
        d.warnings.append(warn)
    head = sample.decode(enc, errors="replace").lstrip("\ufeff").lstrip()
    lines = [ln for ln in head.splitlines() if ln.strip()][:5]
    jsonl = len(lines) >= 2 and all(ln.rstrip(",").startswith("{") and ln.rstrip().endswith("}") for ln in lines[:3]) and not head.startswith("[")
    if o.get("file_type") == "jsonl":
        jsonl = True
    if jsonl:
        d.file_type = "jsonl"
    elif o.get("record_path") is not None:
        d.record_path = o["record_path"] or None
    else:
        import os
        if os.path.getsize(path) <= JSON_ARRAY_LIMIT_BYTES:
            with open(path, encoding=enc) as f:
                try:
                    d.record_path = _find_array_path(json.load(f))
                except ValueError as e:
                    raise DetectError("BAD_JSON", "the file is not valid JSON") from e
    if o.get("record_path") is not None and not jsonl:
        d.record_path = o["record_path"] or None
    recs = []
    for r in iter_json_records(path, d.record_path, jsonl, enc):
        recs.append(r)
        if len(recs) >= SAMPLE_ROWS:
            break
    if not recs:
        raise DetectError("NO_RECORDS", "no records found")
    names: list[str] = []
    for r in recs:
        for k in r:
            if k not in names:
                names.append(k)
    d.null_tokens = list(o["null_tokens"]) if o.get("null_tokens") is not None else []
    d.columns = [dict(zip(("name", "type", "nullable", "null_count"), (n, *infer_type([r.get(n) for r in recs], d.null_tokens)))) for n in names]
    d.row_count, d.row_count_exact = (len(recs), True) if len(recs) < SAMPLE_ROWS else (None, False)
    if len(recs) >= SAMPLE_ROWS:
        d.warnings.append(f"columns were detected from the first {SAMPLE_ROWS} records")
    return d


# ------------------------------------------------------------------------------------------------ xml
def iter_xml_records(path: str, record_tag: str | None) -> Iterator[dict]:
    """Rows are the repeating element: attributes become '@name' columns, child elements become columns (dotted when nested). defusedxml with DTDs
    forbidden, so external entities and entity-expansion bombs are refused."""
    from defusedxml.ElementTree import iterparse
    tag = record_tag
    depth = 0
    stack = []
    with open(path, "rb") as f:
        try:
            for ev, el in iterparse(f, events=("start", "end"), forbid_dtd=True):
                if ev == "start":
                    depth += 1
                    stack.append(el.tag)
                    continue
                depth -= 1
                stack.pop()
                if (tag and _local(el.tag) == tag) or (not tag and depth == 1):  # names are compared without their namespace
                    yield _xml_row(el)
                    el.clear()
        except Exception as e:  # noqa: BLE001 - malformed XML, forbidden DTD/entity, truncated file
            code = "FORBIDDEN_XML" if "DTD" in type(e).__name__ or "Entit" in type(e).__name__ or "forbidden" in str(e).lower() else "BAD_XML"
            raise DetectError(code, "the XML is malformed or uses a forbidden construct (DTD / entities)") from e


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xml_row(el, prefix: str = "") -> dict:
    row: dict = {}
    for k, v in el.attrib.items():
        row[f"{prefix}@{_local(k)}"] = v
    kids = list(el)
    if not kids:
        t = (el.text or "").strip()
        if t and prefix:
            row[prefix.rstrip(".")] = t
        elif t:
            row["#text"] = t
        elif prefix and not el.attrib:
            row[prefix.rstrip(".")] = None  # <salary/> is an explicit empty value, not a missing column
        return row
    seen: dict[str, int] = {}
    for c in kids:
        name = _local(c.tag)
        seen[name] = seen.get(name, 0) + 1
        key = name if seen[name] == 1 else f"{name}[{seen[name]}]"  # repeated children are kept, not overwritten
        sub = _xml_row(c, f"{prefix}{key}.")
        if sub:
            row.update(sub)
        elif (c.text or "").strip():
            row[f"{prefix}{key}"] = c.text.strip()
    return row


def detect_xml(path: str, overrides: dict | None = None) -> Detection:
    o = overrides or {}
    d = Detection(file_type="xml", encoding="utf-8")  # the XML declaration drives the real decoding
    tag = o.get("record_path")
    if not tag:
        from defusedxml.ElementTree import iterparse
        counts: dict[str, int] = {}
        depth = 0
        try:
            with open(path, "rb") as f:
                for ev, el in iterparse(f, events=("start", "end"), forbid_dtd=True):
                    if ev == "start":
                        depth += 1
                        if depth == 2:
                            counts[_local(el.tag)] = counts.get(_local(el.tag), 0) + 1
                    else:
                        depth -= 1
                        if depth >= 1:
                            el.clear()
                    if sum(counts.values()) > 5000:
                        break
        except Exception as e:  # noqa: BLE001
            code = "FORBIDDEN_XML" if "Forbidden" in type(e).__name__ else "BAD_XML"
            raise DetectError(code, "the XML is malformed or uses a forbidden construct (DTD / entities)") from e
        if not counts:
            raise DetectError("NO_RECORDS", "the XML has no child elements to use as records")
        tag = max(counts, key=lambda k: counts[k])
        if len(counts) > 1:
            d.warnings.append(f"the document has several kinds of child elements ({', '.join(sorted(counts))}); using the most frequent: '{tag}'")
    d.record_path = tag
    recs = []
    for r in iter_xml_records(path, tag):
        recs.append(r)
        if len(recs) >= SAMPLE_ROWS:
            break
    if not recs:
        raise DetectError("NO_RECORDS", f"no <{tag}> records found")
    names: list[str] = []
    for r in recs:
        for k in r:
            if k not in names:
                names.append(k)
    d.null_tokens = list(o["null_tokens"]) if o.get("null_tokens") is not None else list(DEFAULT_NULL_TOKENS)
    d.columns = [dict(zip(("name", "type", "nullable", "null_count"), (n, *infer_type([r.get(n) for r in recs], d.null_tokens)))) for n in names]
    d.row_count, d.row_count_exact = (len(recs), True) if len(recs) < SAMPLE_ROWS else (None, False)
    return d


def detect(path: str, file_type: str, overrides: dict | None = None) -> Detection:
    if file_type == "csv":
        return detect_csv(path, overrides)
    if file_type == "xlsx":
        return detect_xlsx(path, overrides)
    if file_type in ("json", "jsonl"):
        return detect_json(path, {**(overrides or {}), **({"file_type": "jsonl"} if file_type == "jsonl" else {})})
    if file_type == "xml":
        return detect_xml(path, overrides)
    raise DetectError("UNSUPPORTED", f"unsupported file type '{file_type}'")

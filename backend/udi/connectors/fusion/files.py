"""FBDI (CSV-in-zip) and HDL (pipe-delimited .dat-in-zip) file generation and validation.

Oracle's real FBDI/HDL templates are large, release-specific and licensed, so UDI does not ship them: a *template
definition* (column lists, types, limits, import settings) is supplied by the customer, stored immutably with a version
(see templates.py) and referenced explicitly by version from the flow, so a published flow never changes behaviour
silently. The rules below implement the documented file formats:

  FBDI: one CSV per interface table, NO header row, columns in template order, UTF-8, dates YYYY/MM/DD,
        datetimes YYYY/MM/DD HH:MM:SS, booleans Y/N (configurable), standard CSV quoting.
  HDL : one .dat per business object: `METADATA|<Object>|<col>|...` then `MERGE|<Object>|<value>|...` per record
        (or DELETE); values may not contain '|' or newlines; dates YYYY/MM/DD.

Everything is validated twice: per record while formatting, and again on the finished zip (an independent structural
check that re-reads what will actually be uploaded)."""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

TYPES = {"string", "integer", "number", "date", "datetime", "boolean"}
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,100}$")
HDL_OPS = ("MERGE", "DELETE")
FIXED_ZIP_TIME = (2020, 1, 1, 0, 0, 0)  # reproducible archives (same input => same bytes => same hash)
MAX_PROBLEMS = 50


class TemplateError(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems[:5]) + (f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""))
        self.problems = problems


class FileProblems(Exception):
    """Records do not satisfy the template. Carries row/column locations, never the offending values."""

    def __init__(self, problems: list[dict]):
        super().__init__(f"{len(problems)} problem(s): " + "; ".join(f"row {p['row']} {p['column']}: {p['message']}" for p in problems[:3])
                         + ("…" if len(problems) > 3 else ""))
        self.problems = problems


# ---------------------------------------------------------------------------------------------- templates
def validate_template(t: dict) -> dict:
    """Return the normalised template or raise TemplateError listing every problem."""
    errs: list[str] = []
    if not isinstance(t, dict):
        raise TemplateError(["template must be an object"])
    kind = t.get("kind")
    if kind not in ("fbdi", "hdl"):
        errs.append("kind must be 'fbdi' or 'hdl'")
    if not _NAME.match(str(t.get("code", ""))):
        errs.append("code must start with a letter and use letters, digits, underscore (max 64)")
    files = t.get("files")
    if not isinstance(files, list) or not files:
        errs.append("files must be a non-empty list")
        files = []
    seen_files: set[str] = set()
    for i, f in enumerate(files):
        where = f"files[{i}]"
        name = str(f.get("name", ""))
        want_ext = ".csv" if kind == "fbdi" else ".dat"
        if not _FILE.match(name) or not name.lower().endswith(want_ext):
            errs.append(f"{where}.name must be a simple file name ending in {want_ext}")
        if name.lower() in seen_files:
            errs.append(f"{where}.name '{name}' is duplicated")
        seen_files.add(name.lower())
        if kind == "hdl":
            if not _NAME.match(str(f.get("object", ""))):
                errs.append(f"{where}.object (the HDL business object name) is required")
            if str(f.get("operation", "MERGE")) not in HDL_OPS:
                errs.append(f"{where}.operation must be one of {HDL_OPS}")
        cols = f.get("columns")
        if not isinstance(cols, list) or not cols:
            errs.append(f"{where}.columns must be a non-empty list")
            continue
        names: set[str] = set()
        for j, c in enumerate(cols):
            cw = f"{where}.columns[{j}]"
            cn = str(c.get("name", ""))
            if not _NAME.match(cn):
                errs.append(f"{cw}.name is invalid")
            if cn.lower() in names:
                errs.append(f"{cw}.name '{cn}' is duplicated (column order is significant, names must be unique)")
            names.add(cn.lower())
            if c.get("type", "string") not in TYPES:
                errs.append(f"{cw}.type must be one of {sorted(TYPES)}")
            ml = c.get("max_length")
            if ml is not None and (not isinstance(ml, int) or isinstance(ml, bool) or ml < 1):
                errs.append(f"{cw}.max_length must be a positive integer")
            if c.get("allowed") is not None and (not isinstance(c["allowed"], list) or not c["allowed"]):
                errs.append(f"{cw}.allowed must be a non-empty list")
    imp = t.get("import") or {}
    if not isinstance(imp, dict):
        errs.append("import must be an object")
    else:
        if not imp.get("account"):
            errs.append("import.account (the UCM document account, e.g. 'fin$/payables$/import$') is required")
        if kind == "fbdi" and not imp.get("job_name"):
            errs.append("import.job_name (the ESS job to run, 'package,JobDefName') is required for fbdi")
    if errs:
        raise TemplateError(errs)
    return t


def template_columns(t: dict, file_name: str | None = None) -> list[str]:
    f = t["files"][0] if file_name is None else next(x for x in t["files"] if x["name"] == file_name)
    return [c["name"] for c in f["columns"]]


# ---------------------------------------------------------------------------------------------- value formatting
def _parse_date(v: Any) -> date | datetime | None:
    if isinstance(v, (date, datetime)):
        return v
    s = str(v).strip().replace("/", "-")
    try:
        return datetime.fromisoformat(s) if ("T" in s or " " in s) else date.fromisoformat(s)
    except ValueError:
        return None


def format_value(col: dict, v: Any, *, hdl: bool = False) -> str:
    """Format one value or raise ValueError with a message that never contains the value."""
    typ = col.get("type", "string")
    if v is None or (isinstance(v, str) and v.strip() == ""):
        if col.get("required"):
            raise ValueError("is required but empty")
        return ""
    if typ == "string":
        s = str(v)
        if hdl and ("|" in s or "\n" in s or "\r" in s):
            raise ValueError("contains a pipe or line break, which HDL cannot carry")
        out = s
    elif typ == "integer":
        try:
            d = Decimal(str(v).strip())
        except InvalidOperation:
            raise ValueError("is not a whole number") from None
        if not d.is_finite() or d != d.to_integral_value():
            raise ValueError("is not a whole number")
        out = str(int(d))
    elif typ == "number":
        try:
            d = Decimal(str(v).strip())
        except InvalidOperation:
            raise ValueError("is not a number") from None
        if not d.is_finite():
            raise ValueError("is not a finite number")
        out = format(d, "f")
    elif typ in ("date", "datetime"):
        d = _parse_date(v)
        if d is None:
            raise ValueError(f"is not a valid {typ} (expected ISO, e.g. 2026-12-31)")
        if typ == "date":
            out = d.strftime(col.get("format", "%Y/%m/%d"))
        else:
            out = (d if isinstance(d, datetime) else datetime(d.year, d.month, d.day)).strftime(col.get("format", "%Y/%m/%d %H:%M:%S"))
    else:  # boolean
        s = str(v).strip().lower()
        if s in ("true", "1", "y", "yes", "t"):
            out = col.get("true_value", "Y")
        elif s in ("false", "0", "n", "no", "f"):
            out = col.get("false_value", "N")
        else:
            raise ValueError("is not a boolean")
    if col.get("allowed") is not None and out not in [str(a) for a in col["allowed"]]:
        raise ValueError("is not one of the allowed values")
    if col.get("max_length") is not None and len(out) > col["max_length"]:
        raise ValueError(f"is longer than {col['max_length']} characters")
    return out


@dataclass
class Formatted:
    files: dict[str, str]  # file name -> text for the chunk (CSV body, or HDL record lines)
    rows: int
    ignored_fields: set[str]


def format_records(template: dict, records: list[dict], *, file_field: str | None = None, operation_field: str | None = None,
                   first_row_number: int = 1) -> Formatted:
    """Format a chunk. Raises FileProblems (with row/column locations) if any record is invalid."""
    hdl = template["kind"] == "hdl"
    by_name = {f["name"]: f for f in template["files"]}
    default = template["files"][0]["name"]
    bufs = {n: io.StringIO() for n in by_name}
    writers = {n: csv.writer(bufs[n], lineterminator="\n") for n in by_name}
    problems: list[dict] = []
    ignored: set[str] = set()
    counts = 0
    for i, rec in enumerate(records):
        row_no = first_row_number + i
        fname = default
        if file_field and rec.get(file_field) not in (None, ""):
            fname = str(rec[file_field])
            if fname not in by_name:
                problems.append({"row": row_no, "column": file_field, "message": "names a file that is not in the template"})
                continue
        f = by_name[fname]
        cols = f["columns"]
        known = {c["name"].lower(): c["name"] for c in cols}
        lower = {str(k).lower(): v for k, v in rec.items()}
        ignored |= {k for k in rec if str(k).lower() not in known and k not in (file_field, operation_field)}
        values, bad = [], False
        for c in cols:
            try:
                values.append(format_value(c, lower.get(c["name"].lower()), hdl=hdl))
            except ValueError as e:
                bad = True
                if len(problems) < MAX_PROBLEMS:
                    problems.append({"row": row_no, "column": c["name"], "message": str(e)})
        if bad:
            continue
        if hdl:
            op = str(rec.get(operation_field)).upper() if operation_field and rec.get(operation_field) else f.get("operation", "MERGE")
            if op not in HDL_OPS:
                problems.append({"row": row_no, "column": operation_field or "operation", "message": f"must be one of {HDL_OPS}"})
                continue
            bufs[fname].write("|".join([op, f["object"], *values]) + "\n")
        else:
            writers[fname].writerow(values)
        counts += 1
    if problems:
        raise FileProblems(problems)
    return Formatted({n: b.getvalue() for n, b in bufs.items() if b.getvalue()}, counts, ignored)


# ---------------------------------------------------------------------------------------------- package
def build_package(template: dict, parts: list[dict], *, max_uncompressed: int = 500_000_000, include_empty: bool = False) -> tuple[bytes, dict]:
    """parts: spooled chunk payloads {"rows": n, "files": {name: text}} in chunk order. Returns (zip bytes, stats)."""
    hdl = template["kind"] == "hdl"
    texts: dict[str, list[str]] = {f["name"]: [] for f in template["files"]}
    rows: dict[str, int] = {n: 0 for n in texts}
    for p in parts:
        for name, text in p["files"].items():
            texts[name].append(text)
            rows[name] += text.count("\n")
    total = 0
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in template["files"]:
            body = "".join(texts[f["name"]])
            if not body and not include_empty:
                continue
            if hdl:
                body = "|".join(["METADATA", f["object"], *[c["name"] for c in f["columns"]]]) + "\n" + body
            data = body.encode("utf-8")
            total += len(data)
            if total > max_uncompressed:
                raise FileProblems([{"row": 0, "column": "-", "message": f"package exceeds the {max_uncompressed:,} byte limit"}])
            zi = zipfile.ZipInfo(f["name"], FIXED_ZIP_TIME)
            zi.compress_type, zi.external_attr = zipfile.ZIP_DEFLATED, 0o644 << 16
            z.writestr(zi, data)
    out = buf.getvalue()
    problems = validate_package(out, template)
    if problems:
        raise FileProblems(problems)
    return out, {"files": {n: c for n, c in rows.items() if c}, "rows": sum(rows.values()), "zip_bytes": len(out), "uncompressed_bytes": total}


def validate_package(zip_bytes: bytes, template: dict) -> list[dict]:
    """Independent structural check of the finished archive (what will really be uploaded)."""
    hdl = template["kind"] == "hdl"
    probs: list[dict] = []
    by_name = {f["name"]: f for f in template["files"]}
    try:
        z = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        return [{"row": 0, "column": "-", "message": "not a valid zip archive"}]
    names = z.namelist()
    if not names:
        return [{"row": 0, "column": "-", "message": "the archive is empty: nothing to import"}]
    for n in names:
        if n not in by_name:
            probs.append({"row": 0, "column": n, "message": "file is not part of the template"})
    if len(set(names)) != len(names):
        probs.append({"row": 0, "column": "-", "message": "duplicate file names in the archive"})
    for n in names:
        if n not in by_name:
            continue
        try:
            text = z.read(n).decode("utf-8")
        except UnicodeDecodeError:
            probs.append({"row": 0, "column": n, "message": "is not valid UTF-8"})
            continue
        ncols = len(by_name[n]["columns"])
        if hdl:
            lines = text.split("\n")
            if lines and lines[-1] == "":
                lines.pop()
            if not lines or not lines[0].startswith("METADATA|"):
                probs.append({"row": 1, "column": n, "message": "the first line must be METADATA|..."})
                continue
            if len(lines[0].split("|")) != ncols + 2:
                probs.append({"row": 1, "column": n, "message": "METADATA column count does not match the template"})
            for i, ln in enumerate(lines[1:], 2):
                parts = ln.split("|")
                if parts[0] not in HDL_OPS or len(parts) != ncols + 2:
                    probs.append({"row": i, "column": n, "message": "line is not OPERATION|Object|<values> with the template's column count"})
                if len(probs) >= MAX_PROBLEMS:
                    break
        else:
            for i, row in enumerate(csv.reader(io.StringIO(text), strict=True), 1):
                if len(row) != ncols:
                    probs.append({"row": i, "column": n, "message": f"has {len(row)} columns, the template defines {ncols}"})
                    if len(probs) >= MAX_PROBLEMS:
                        break
    return probs[:MAX_PROBLEMS]

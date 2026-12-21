"""Streaming row readers for managed files, driven by the stored detection/override options. Constant memory for csv, jsonl, xlsx and xml;
`json` arrays are parsed whole (bounded by JSON_ARRAY_LIMIT_BYTES in detect.py). Values: csv/xml are text with null tokens turned into None;
xlsx and json keep their native types."""
from __future__ import annotations

import csv
from typing import Iterator

from udi.files import detect as D


def iter_rows(path: str, opts: dict) -> Iterator[dict]:
    ft = opts.get("file_type")
    toks = set(opts.get("null_tokens") if opts.get("null_tokens") is not None else D.DEFAULT_NULL_TOKENS)
    if ft == "csv":
        yield from _csv(path, opts, toks)
    elif ft == "xlsx":
        yield from _xlsx(path, opts, toks)
    elif ft in ("json", "jsonl"):
        for r in D.iter_json_records(path, opts.get("record_path"), ft == "jsonl", opts.get("encoding") or "utf-8"):
            yield r
    elif ft == "xml":
        for r in D.iter_xml_records(path, opts.get("record_path")):
            yield {k: (None if isinstance(v, str) and v.strip() in toks else v) for k, v in r.items()}
    else:
        raise D.DetectError("UNSUPPORTED", f"unsupported file type '{ft}'")


def _csv(path: str, o: dict, toks: set) -> Iterator[dict]:
    names = [c["name"] for c in o.get("columns") or []]
    with open(path, newline="", encoding=o.get("encoding") or "utf-8") as f:
        rd = csv.reader(f, delimiter=o.get("delimiter") or ",")
        first = True
        for row in rd:
            if not any(c.strip() for c in row):
                continue
            if first:
                first = False
                if o.get("has_header", True):
                    continue
            vals = [None if c.strip() in toks else c for c in row]
            if len(vals) < len(names):
                vals += [None] * (len(names) - len(vals))
            yield dict(zip(names, vals))  # extra trailing fields beyond the known columns are dropped (reported as a warning at detection)


def _xlsx(path: str, o: dict, toks: set) -> Iterator[dict]:
    from openpyxl import load_workbook
    names = [c["name"] for c in o.get("columns") or []]
    fh = open(path, "rb")  # a file object, because openpyxl insists on a .xlsx file name for paths
    wb = load_workbook(fh, read_only=True, data_only=True)
    try:
        ws = wb[o["sheet"]] if o.get("sheet") else wb.worksheets[0]
        first = True
        for row in ws.iter_rows(values_only=True):
            if all(v is None or (isinstance(v, str) and not v.strip()) for v in row):
                continue
            if first:
                first = False
                if o.get("has_header", True):
                    continue
            vals = [None if (v is None or (isinstance(v, str) and v.strip() in toks)) else v for v in row]
            vals += [None] * (len(names) - len(vals))
            yield dict(zip(names, vals))
    finally:
        wb.close()
        fh.close()

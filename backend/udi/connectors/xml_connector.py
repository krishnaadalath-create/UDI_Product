"""XML file connector (local directory): streaming read, idempotent reconcilable write.

Read:  records are the repeating element (auto-detected, or options {"record": "person"}); attributes become '@name' columns, nested elements dotted
       columns ('address.city'), repeated children 'phone', 'phone[2]'. Parsed with defusedxml and DTDs forbidden (XXE / entity-expansion attacks are
       refused). Constant memory: a record is released as soon as it has been read. Records are padded with the columns found in the sample, so a
       sparse document gives the engine complete rows; an empty element reads as an empty value.
Write: each chunk is stored atomically as a part file keyed by its idempotency key; `finalize_write` assembles ONE well-formed document
       (<?xml?> + root + records) with an atomic rename, so a reader never sees a half-written or unclosed file and a retried chunk is never written twice.
       Options: {"root": "people", "record": "person", "mode": "overwrite"|"append", "columns": [...]}; a column '@id' is an attribute, 'a.b' nests, 'phone[2]'
       is a repeated child. Characters that are not valid in XML 1.0 are replaced with U+FFFD (visible, never silently dropped)."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Iterator, Optional

from udi.connectors.files_common import list_files, resolve, validate_base
from udi.files import detect as D
from udi.sdk import Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema, RecordBatch, WriteResult

_BAD_NAME = re.compile(r"[^A-Za-z0-9_.\-]")
_BAD_CHAR = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_IDX = re.compile(r"^(.*)\[(\d+)\]$")
STALE_PART_HOURS = 72


def xml_name(seg: str) -> str:
    s = _BAD_NAME.sub("_", seg)
    return s if s and (s[0].isalpha() or s[0] == "_") else "_" + s


def _text(v) -> str:
    if isinstance(v, bool):
        s = "true" if v else "false"
    elif isinstance(v, (datetime, date)):
        s = v.isoformat()
    elif isinstance(v, (Decimal, int, float, str)):
        s = str(v)
    elif isinstance(v, (bytes, bytearray)):
        import base64
        s = base64.b64encode(bytes(v)).decode()
    else:
        s = str(v)
    return _BAD_CHAR.sub("\ufffd", s)


def build_record(tag: str, rec: dict, columns: list[str]) -> ET.Element:
    root = ET.Element(xml_name(tag))
    for col in columns:
        v = rec.get(col)
        segs = col.split(".")
        parent = root
        for i, seg in enumerate(segs):
            last = i == len(segs) - 1
            if last and seg.startswith("@"):
                if v is not None:
                    parent.set(xml_name(seg[1:]), _text(v))
                break
            m = _IDX.match(seg)
            name, n = (m.group(1), int(m.group(2))) if m else (seg, 1)
            name = xml_name(name)
            existing = [c for c in parent if c.tag == name]
            el = existing[n - 1] if len(existing) >= n else ET.SubElement(parent, name)  # the n-th repeated child: reuse it if it exists, else add it
            if last:
                if v is not None:
                    el.text = _text(v)
            parent = el
    return root


class XmlConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        self.base = Path(config.settings.get("base_dir", "")).resolve()

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="xml", can_read=True, can_write=True, schema_discovery=True, pagination=True, bulk=True, idempotency=True,
                            secure_agent_compatible=True)

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        return validate_base(config)

    def test_connection(self) -> None:
        if not self.base.is_dir():
            raise ConnectorError(f"base_dir not found: {self.base}", "NOT_FOUND")

    def _path(self, name: str) -> Path:
        return resolve(self.base, name)

    # ------------------------------------------------------------------ read
    def _existing(self, name: str) -> Path:
        p = self._path(name)
        if not p.is_file():
            raise ConnectorError(f"file not found: {name}", "NOT_FOUND")
        return p

    def _detect(self, name: str, options: dict | None) -> tuple[Path, D.Detection]:
        p = self._existing(name)
        rec = (options or {}).get("record") or (options or {}).get("record_path")
        try:
            return p, D.detect_xml(str(p), {"record_path": rec} if rec else {})
        except D.DetectError as e:
            raise ConnectorError(e.message, e.code) from e

    def list_objects(self, kind=None, schema=None, search="", limit=500) -> list[dict]:
        """Files in base_dir for the designer's drop-down."""
        return list_files(self.base, (".xml",), kind, search, max(1, min(int(limit), 2000)))

    def discover_schema(self, object_name: str, options: dict | None = None) -> ObjectSchema:
        _, det = self._detect(object_name, options)
        return ObjectSchema(name=object_name, fields=[FieldSchema(name=c["name"], type=c["type"], nullable=c["nullable"]) for c in det.columns])

    def read(self, object_name: str, *, batch_size: int, cursor: Optional[str] = None, options: dict | None = None) -> Iterator[RecordBatch]:
        p, det = self._detect(object_name, options)
        cols = [c["name"] for c in det.columns]
        skip, pos, buf = int(cursor or 0), 0, []
        try:
            for row in D.iter_xml_records(str(p), det.record_path):
                pos += 1
                if pos <= skip:
                    continue
                buf.append({**{c: None for c in cols}, **row})  # complete rows: the engine reads a missing column as an error
                if len(buf) >= batch_size:
                    yield RecordBatch(records=buf, next_cursor=str(pos))
                    buf = []
        except D.DetectError as e:
            raise ConnectorError(e.message, e.code) from e
        if buf:
            yield RecordBatch(records=buf)

    # ------------------------------------------------------------------ write
    def _parts_root(self, name: str) -> Path:
        return self._path(name + ".udi-parts")

    @staticmethod
    def _split_key(key: str) -> tuple[str, str]:
        """key = run:target:seq  ->  (directory, part file name); anything else is still stored, just unordered."""
        bits = key.split(":")
        if len(bits) >= 3 and bits[-1].isdigit():
            return hashlib.sha256(":".join(bits[:-1]).encode()).hexdigest()[:16], f"{int(bits[-1]):08d}.part"
        return "misc", hashlib.sha256(key.encode()).hexdigest()[:24] + ".part"

    def _part(self, name: str, key: str) -> Path:
        d, f = self._split_key(key)
        return self._parts_root(name) / d / f

    def prepare_write(self, object_name: str) -> None:
        self._path(object_name).parent.mkdir(parents=True, exist_ok=True)
        root = self._parts_root(object_name)
        if root.is_dir():  # parts of runs that crashed and never came back are not kept forever
            cutoff = time.time() - STALE_PART_HOURS * 3600
            for d in root.iterdir():
                if d.is_dir() and d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)

    def reconcile(self, object_name: str, idempotency_key: str) -> Optional[bool]:
        return self._part(object_name, idempotency_key).is_file()  # parts are renamed into place atomically: present = fully written

    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        o = options or {}
        part = self._part(object_name, idempotency_key)
        if part.is_file():
            return WriteResult(written=0, skipped_duplicate=True)
        cols = o.get("columns") or (list(records[0].keys()) if records else [])
        tag = o.get("record") or "record"
        part.parent.mkdir(parents=True, exist_ok=True)
        tmp = part.with_suffix(".tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                for rec in records:
                    f.write("  " + ET.tostring(build_record(tag, rec, cols), encoding="unicode") + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, part)
        except (OSError, ValueError) as e:
            tmp.unlink(missing_ok=True)
            raise ConnectorError(f"could not write the XML part: {type(e).__name__}", "WRITE_FAILED", True) from e
        return WriteResult(written=len(records))

    def finalize_write(self, object_name: str, *, options: dict | None = None) -> None:
        """Assemble the document from this run's parts. Idempotent: a marker records the run that was published, so a resumed run does it once."""
        o = options or {}
        final = self._path(object_name)
        marker = Path(str(final) + ".udi-final")
        run_key = f"{o.get('run_id', '')}:{o.get('target_id', '')}"
        if marker.is_file() and marker.read_text(encoding="utf-8") == run_key and final.is_file():
            return
        d = self._parts_root(object_name) / hashlib.sha256(run_key.encode()).hexdigest()[:16]
        parts = sorted(d.glob("*.part")) if d.is_dir() else []
        root_tag = xml_name(o.get("root") or "records")
        tmp = Path(str(final) + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as out:
                out.write(f'<?xml version="1.0" encoding="UTF-8"?>\n<{root_tag}>\n')
                if o.get("mode") == "append" and final.is_file():
                    out.write(self._existing_children(final))
                for p in parts:
                    with open(p, encoding="utf-8") as f:
                        shutil.copyfileobj(f, out)
                out.write(f"</{root_tag}>\n")
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, final)
            marker.write_text(run_key, encoding="utf-8")
        except OSError as e:
            tmp.unlink(missing_ok=True)
            raise ConnectorError(f"could not publish the XML document: {type(e).__name__}", "WRITE_FAILED", True) from e
        shutil.rmtree(d, ignore_errors=True)
        try:
            self._parts_root(object_name).rmdir()  # only succeeds when no other run is using it
        except OSError:
            pass

    @staticmethod
    def _existing_children(path: Path) -> str:
        """The records of the file being appended to, re-serialised one per line (streamed; DTDs forbidden)."""
        from defusedxml.ElementTree import iterparse
        out, depth = [], 0
        try:
            with open(path, "rb") as f:
                for ev, el in iterparse(f, events=("start", "end"), forbid_dtd=True):
                    if ev == "start":
                        depth += 1
                    else:
                        depth -= 1
                        if depth == 1:
                            out.append("  " + ET.tostring(el, encoding="unicode") + "\n")
                            el.clear()
        except Exception as e:  # noqa: BLE001
            raise ConnectorError("the existing file is not valid XML, so it cannot be appended to", "BAD_XML") from e
        return "".join(out)

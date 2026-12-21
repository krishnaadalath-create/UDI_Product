"""Detection, validation, reading and scanning of uploaded files: pure logic, no HTTP."""
import csv
import io
import json
import socket
import struct
import threading
import zipfile
from datetime import date, datetime

import pytest
from openpyxl import Workbook

from udi.files import detect as D
from udi.files import readers
from udi.files import scan as S
from udi.files import validate as V


def w(tmp_path, name, data, mode="wb"):
    p = tmp_path / name
    p.write_bytes(data) if isinstance(data, bytes) else p.write_text(data, encoding="utf-8")
    return str(p)


def xlsx(tmp_path, name, sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for r in rows:
            ws.append(r)
    p = str(tmp_path / name)
    wb.save(p)
    return p


# ---------------------------------------------------------------- encoding
@pytest.mark.parametrize("raw,enc,bom", [
    ("id,name\n1,Ann\n".encode("utf-8-sig"), "utf-8-sig", True), ("id,name\n1,Ann\n".encode("utf-8"), "utf-8", False),
    ("id,name\n1,Ann\n".encode("utf-16"), "utf-16", True), ("id,name\n1,Zoë\n".encode("cp1252"), "cp1252", False)])
def test_encoding_detection(raw, enc, bom):
    e, b, warn = D.detect_encoding(raw)
    assert (e, b) == (enc, bom) and (warn is None) == (enc != "cp1252")


def test_utf8_cut_in_the_middle_of_a_character_is_still_utf8():
    raw = ("name\n" + "é" * 100).encode("utf-8")
    assert D.detect_encoding(raw[:-1])[0] == "utf-8"  # a sample boundary must not demote the file to cp1252


def test_binary_data_is_not_text():
    with pytest.raises(D.DetectError) as e:
        D.detect_encoding(b"\x00\x01\x02" * 100 + b"\xff\xfe\xfd")
    assert e.value.code == "BINARY"


# ---------------------------------------------------------------- delimiter / header / types
@pytest.mark.parametrize("d", [",", ";", "\t", "|"])
def test_delimiter_detection(tmp_path, d):
    rows = [["id", "name", "amount"]] + [[str(i), f"n{i}", f"{i}.5"] for i in range(1, 30)]
    buf = io.StringIO(); csv.writer(buf, delimiter=d).writerows(rows)
    det = D.detect_csv(w(tmp_path, "a.csv", buf.getvalue()))
    assert det.delimiter == d and [c["name"] for c in det.columns] == ["id", "name", "amount"] and det.has_header is True
    assert [c["type"] for c in det.columns] == ["integer", "string", "number"] and det.row_count == 29 and det.row_count_exact is True


def test_commas_inside_quotes_do_not_fool_the_delimiter(tmp_path):
    txt = 'id;note\n1;"a, b, c, d"\n2;"x, y, z"\n3;"p, q"\n'
    assert D.detect_csv(w(tmp_path, "q.csv", txt)).delimiter == ";"


def test_header_detection_and_headerless_files(tmp_path):
    h = D.detect_csv(w(tmp_path, "h.csv", "name,age\nAnn,30\nBob,41\nCy,25\n"))
    assert h.has_header is True and h.header_confidence == "high"
    n = D.detect_csv(w(tmp_path, "n.csv", "1,2,3\n4,5,6\n7,8,9\n"))
    assert n.has_header is False and [c["name"] for c in n.columns] == ["column_1", "column_2", "column_3"] and n.row_count == 3
    forced = D.detect_csv(w(tmp_path, "f.csv", "1,2,3\n4,5,6\n"), {"has_header": True})
    assert forced.header_confidence == "set by you" and [c["name"] for c in forced.columns] == ["1", "2", "3"]


def test_duplicate_and_empty_headers_are_reported_not_silently_renamed(tmp_path):
    d = D.detect_csv(w(tmp_path, "d.csv", "id,name,name,\n1,a,b,c\n2,d,e,f\n"))
    assert d.problems == ["duplicate column names: name"] and any("empty" in x for x in d.warnings)
    assert "column_4" in [c["name"] for c in d.columns]


def test_type_inference_and_null_handling():
    assert D.infer_type(["1", "2", ""]) == ("integer", True, 1)
    assert D.infer_type(["1.5", "2", "N/A"]) == ("number", True, 1)
    assert D.infer_type(["true", "No", "yes"])[0] == "boolean"
    assert D.infer_type(["2026-01-31", "2025-12-01"])[0] == "date" and D.infer_type(["2026-01-31T10:00:00", "2026-01-31 11:30"])[0] == "datetime"
    assert D.infer_type(["00123", "00456"])[0] == "string"  # leading zeros are identifiers, not numbers
    assert D.infer_type(["NA", "NA"])[0] == "string"  # "NA" is a real value (Namibia, "not applicable" columns): not a default null token
    assert D.infer_type(["1", "x"])[0] == "string" and D.infer_type([None, None]) == ("string", True, 2)
    assert D.infer_type([1, 2.5])[0] == "number" and D.infer_type([True, False])[0] == "boolean" and D.infer_type([date(2026, 1, 1)])[0] == "date"
    assert D.infer_type([datetime(2026, 1, 1, 5)])[0] == "datetime"
    assert D.infer_type(["-", "5"], null_tokens=["-"])[0] == "integer"  # a user-chosen null token


def test_custom_null_tokens_apply_when_reading(tmp_path):
    p = w(tmp_path, "n.csv", "id,v\n1,-\n2,5\n3,\n")
    det = D.detect_csv(p, {"null_tokens": ["-"]})
    rows = list(readers.iter_rows(p, {**det.as_dict()}))
    assert rows == [{"id": "1", "v": None}, {"id": "2", "v": "5"}, {"id": "3", "v": ""}]  # only the chosen token is null


def test_ragged_rows_and_blank_lines(tmp_path):
    d = D.detect_csv(w(tmp_path, "r.csv", "a,b,c\n1,2,3\n\n4,5\n6,7,8\n"))
    assert d.row_count == 3 and any("different number of fields" in x for x in d.warnings)
    rows = list(readers.iter_rows(str(tmp_path / "r.csv"), d.as_dict()))
    assert rows[1] == {"a": "4", "b": "5", "c": None}  # a short row is padded, never shifted


def test_encoding_override_fixes_a_wrong_guess(tmp_path):
    p = w(tmp_path, "e.csv", "name\nZoë\n".encode("cp1252"))
    assert D.detect_csv(p).encoding == "cp1252"
    assert list(readers.iter_rows(p, D.detect_csv(p).as_dict())) == [{"name": "Zoë"}]
    with pytest.raises(D.DetectError):
        D.detect_csv(p, {"encoding": "no-such-codec"})


def test_empty_file_and_single_column(tmp_path):
    with pytest.raises(D.DetectError) as e:
        D.detect_csv(w(tmp_path, "z.csv", b"   \n\n"))
    assert e.value.code == "EMPTY"
    one = D.detect_csv(w(tmp_path, "o.csv", "name\nAnn\nBob\n"))
    assert [c["name"] for c in one.columns] == ["name"] and one.row_count == 2


def test_a_large_file_is_described_from_a_sample_and_counted_by_streaming(tmp_path):
    p = tmp_path / "big.csv"
    with open(p, "w", newline="") as f:
        wr = csv.writer(f); wr.writerow(["id", "name"])
        for i in range(60000):
            wr.writerow([i, f"name-{i}"])
    det = D.detect_csv(str(p))
    assert det.row_count == 60000 and det.row_count_exact is True and det.columns[0]["type"] == "integer"
    n = sum(1 for _ in readers.iter_rows(str(p), det.as_dict()))
    assert n == 60000


# ---------------------------------------------------------------- excel
def test_excel_sheets_header_types_and_sheet_selection(tmp_path):
    p = xlsx(tmp_path, "b.xlsx", {"Staff": [["id", "name", "hired", "salary"], [1, "Ann", datetime(2024, 1, 31), 5000.5], [2, "Bob", datetime(2024, 2, 1), None]],
                                  "Other": [["code"], ["X"], ["Y"], ["Z"]]})
    d = D.detect_xlsx(p)
    assert d.sheet == "Staff" and [s["name"] for s in d.sheets] == ["Staff", "Other"] and any("2 sheets" in x for x in d.warnings)
    assert [(c["name"], c["type"], c["nullable"]) for c in d.columns] == [("id", "integer", False), ("name", "string", False), ("hired", "datetime", False), ("salary", "number", True)]
    other = D.detect_xlsx(p, {"sheet": "Other"})
    assert [c["name"] for c in other.columns] == ["code"] and list(readers.iter_rows(p, other.as_dict())) == [{"code": "X"}, {"code": "Y"}, {"code": "Z"}]
    with pytest.raises(D.DetectError) as e:
        D.detect_xlsx(p, {"sheet": "Nope"})
    assert e.value.code == "NO_SHEET"
    rows = list(readers.iter_rows(p, d.as_dict()))
    assert rows[0]["hired"] == datetime(2024, 1, 31) and rows[1]["salary"] is None  # native types survive


def test_excel_duplicate_headers_and_corrupt_workbooks(tmp_path):
    p = xlsx(tmp_path, "d.xlsx", {"S": [["a", "a"], [1, 2]]})
    assert D.detect_xlsx(p).problems == ["duplicate column names: a"]
    with pytest.raises(D.DetectError):
        D.detect_xlsx(w(tmp_path, "bad.xlsx", b"PK\x03\x04 not really"))


# ---------------------------------------------------------------- json / jsonl / xml
def test_json_array_nested_object_and_record_path(tmp_path):
    arr = [{"id": 1, "who": {"name": "Ann", "tags": ["a", "b"]}, "ok": True}, {"id": 2, "who": {"name": "Bob"}, "ok": None}]
    d = D.detect_json(w(tmp_path, "a.json", json.dumps(arr)))
    assert d.record_path is None and [c["name"] for c in d.columns] == ["id", "who.name", "who.tags", "ok"]
    rows = list(readers.iter_rows(str(tmp_path / "a.json"), d.as_dict()))
    assert rows[0]["who.name"] == "Ann" and rows[0]["who.tags"] == '["a", "b"]' and rows[1]["ok"] is None  # lists are kept as JSON text
    wrapped = D.detect_json(w(tmp_path, "w.json", json.dumps({"meta": {"n": 2}, "result": {"items": arr}})))
    assert wrapped.record_path == "result.items" and len(list(readers.iter_rows(str(tmp_path / "w.json"), wrapped.as_dict()))) == 2


def test_jsonl_and_bad_json(tmp_path):
    p = w(tmp_path, "l.jsonl", '{"id":1,"v":"a"}\n{"id":2,"v":"b"}\n{"id":3}\n')
    d = D.detect_json(p)
    assert d.file_type == "jsonl" and [c["name"] for c in d.columns] == ["id", "v"] and d.columns[1]["nullable"] is True
    assert len(list(readers.iter_rows(p, d.as_dict()))) == 3
    with pytest.raises(D.DetectError) as e:
        D.detect_json(w(tmp_path, "b.json", '{"a": [1, 2,'))
    assert e.value.code == "BAD_JSON"


def test_xml_records_attributes_nesting_and_repeats(tmp_path):
    xml = ('<?xml version="1.0"?><staff><person id="1"><name>Ann</name><address><city>Oslo</city></address><phone>1</phone><phone>2</phone></person>'
           '<person id="2"><name>Bob</name></person><meta>x</meta></staff>')
    p = w(tmp_path, "s.xml", xml)
    d = D.detect_xml(p)
    assert d.record_path == "person" and any("several kinds" in x for x in d.warnings)
    assert [c["name"] for c in d.columns] == ["@id", "name", "address.city", "phone", "phone[2]"]
    rows = list(readers.iter_rows(p, d.as_dict()))
    assert rows[0] == {"@id": "1", "name": "Ann", "address.city": "Oslo", "phone": "1", "phone[2]": "2"} and rows[1] == {"@id": "2", "name": "Bob"}


def test_xml_with_dtd_entities_or_malformed_is_refused(tmp_path):
    bomb = '<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><r><x>&b;</x><x>y</x></r>'
    xxe = '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY f SYSTEM "file:///etc/passwd">]><r><x>&f;</x><x>y</x></r>'
    for name, doc in (("bomb.xml", bomb), ("xxe.xml", xxe)):
        with pytest.raises(D.DetectError) as e:
            D.detect_xml(w(tmp_path, name, doc))
        assert e.value.code == "FORBIDDEN_XML"
    with pytest.raises(D.DetectError) as e:
        D.detect_xml(w(tmp_path, "m.xml", "<r><x>1</x><x>"))
    assert e.value.code == "BAD_XML"


# ---------------------------------------------------------------- validation
def test_file_names_are_cleaned_and_types_are_an_allowlist():
    assert V.clean_name("../../etc/passwd.csv") == "passwd.csv" and V.clean_name("C:\\Users\\x\\data.csv") == "data.csv"
    assert V.clean_name("a\x00b\x1f.csv") == "ab.csv" and len(V.clean_name("x" * 500 + ".csv")) == 200
    for bad in ("", "...", "CON.csv", "nul.txt"):
        with pytest.raises(V.FileRejected):
            V.clean_name(bad)
    assert [V.type_from_name(n) for n in ("a.CSV", "a.tsv", "a.txt", "a.json", "a.ndjson", "a.xml", "a.xlsx")] == ["csv", "csv", "csv", "json", "jsonl", "xml", "xlsx"]
    for bad in ("a.exe", "a.csv.exe", "a.html", "a.svg", "a.zip", "a.xls", "a.xlsm", "a.js", "a", "a."):
        with pytest.raises(V.FileRejected) as e:
            V.type_from_name(bad)
        assert e.value.code == "UNSUPPORTED_TYPE"


@pytest.mark.parametrize("name,content,code", [
    ("a.csv", b"MZ\x90\x00" + b"\x00" * 50, "BAD_CONTENT"), ("a.csv", b"%PDF-1.7 ...", "BAD_CONTENT"), ("a.csv", b"\x89PNG\r\n", "BAD_CONTENT"),
    ("a.csv", b"<!DOCTYPE html><html><script>alert(1)</script>", "BAD_CONTENT"), ("a.json", b"<svg onload=alert(1)>", "BAD_CONTENT"), ("a.csv", b"PK\x03\x04zip", "BAD_CONTENT"),
    ("a.csv", b"\xd0\xcf\x11\xe0legacy", "BAD_CONTENT"), ("a.csv", b"", "EMPTY"), ("a.xlsx", b"just text", "BAD_CONTENT")])
def test_content_sniffing_beats_the_extension(tmp_path, name, content, code):
    p = tmp_path / "up"; p.write_bytes(content)
    with pytest.raises(V.FileRejected) as e:
        V.validate_upload(str(p), name, len(content), 1 << 20)
    assert e.value.code == code


def test_size_limit_and_a_normal_file_passes(tmp_path):
    p = tmp_path / "ok.csv"; p.write_text("a,b\n1,2\n")
    assert V.validate_upload(str(p), "ok.csv", p.stat().st_size, 1 << 20) == "csv"
    with pytest.raises(V.FileRejected) as e:
        V.validate_upload(str(p), "ok.csv", 10 << 20, 1 << 20)
    assert e.value.code == "TOO_LARGE"


def test_workbooks_with_macros_zip_bombs_or_unsafe_parts_are_refused(tmp_path):
    def zipped(name, members, compress=zipfile.ZIP_DEFLATED):
        p = tmp_path / name
        with zipfile.ZipFile(p, "w", compress) as z:
            for n, data in members.items():
                z.writestr(n, data)
        return str(p)
    base = {"[Content_Types].xml": "<x/>", "xl/workbook.xml": "<w/>"}
    ok = zipped("ok.xlsx", base)
    assert V.validate_upload(ok, "ok.xlsx", 100, 1 << 20) == "xlsx"
    for name, extra, code in (("macro.xlsx", {"xl/vbaProject.bin": "x"}, "MACROS"), ("exe.xlsx", {"xl/embed/run.exe": "x"}, "BAD_CONTENT"), ("slip.xlsx", {"../evil.xml": "x"}, "BAD_CONTENT")):
        with pytest.raises(V.FileRejected) as e:
            V.validate_upload(zipped(name, {**base, **extra}), name, 100, 1 << 20)
        assert e.value.code == code
    bomb = zipped("bomb.xlsx", {**base, "xl/sheet.xml": "A" * (60 << 20)})  # ~60 MB of zeros compresses to a few KB
    with pytest.raises(V.FileRejected) as e:
        V.validate_upload(bomb, "bomb.xlsx", 100, 1 << 30)
    assert e.value.code == "ARCHIVE_BOMB"
    with pytest.raises(V.FileRejected):
        V.validate_upload(zipped("incomplete.xlsx", {"hello.txt": "x"}), "incomplete.xlsx", 100, 1 << 20)


# ---------------------------------------------------------------- malware scanning: a fake clamd that speaks the real INSTREAM protocol
class FakeClamd:
    def __init__(self, signature=b"EICAR", reply=None):
        self.sig, self.reply, self.received = signature, reply, 0
        self.sock = socket.socket(); self.sock.bind(("127.0.0.1", 0)); self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                buf = b""
                while len(buf) < 10:
                    buf += c.recv(10 - len(buf))
                assert buf == b"zINSTREAM\0"
                data = b""
                while True:
                    h = b""
                    while len(h) < 4:
                        h += c.recv(4 - len(h))
                    n = struct.unpack("!I", h)[0]
                    if n == 0:
                        break
                    left = n
                    while left:
                        part = c.recv(min(left, 65536)); data += part; left -= len(part)
                self.received = len(data)
                c.sendall(self.reply or (b"stream: Eicar-Test-Signature FOUND\0" if self.sig in data else b"stream: OK\0"))

    def close(self):
        self.sock.close()


def test_clamd_scanner_streams_the_file_and_reads_the_verdict(tmp_path):
    clam = FakeClamd()
    try:
        good, bad = w(tmp_path, "g.csv", "a,b\n1,2\n" * 20000), w(tmp_path, "b.csv", "a,b\nEICAR,2\n")
        sc = S.ClamdScanner("127.0.0.1", clam.port)
        r = sc.scan(good)
        assert r.status == "clean" and clam.received == (tmp_path / "g.csv").stat().st_size  # all bytes were streamed, in chunks
        r = sc.scan(bad)
        assert r.status == "infected" and "Eicar-Test-Signature" in r.detail
    finally:
        clam.close()
    down = S.ClamdScanner("127.0.0.1", clam.port, timeout=1).scan(good)
    assert down.status == "error" and "could not be reached" in down.detail
    weird = FakeClamd(reply=b"INSTREAM size limit exceeded. ERROR\0")
    try:
        assert S.ClamdScanner("127.0.0.1", weird.port).scan(good).status == "error"
    finally:
        weird.close()


def test_scan_policy_fails_closed_only_when_required():
    clean, inf = S.ScanResult("clean"), S.ScanResult("infected", "x")
    err, skipped = S.ScanResult("error", "down"), S.ScanResult("skipped")
    assert S.decide(clean, False) == ("READY", "clean") and S.decide(inf, False) == ("QUARANTINED", "infected")
    assert S.decide(err, False) == ("READY", "scan_failed") and S.decide(skipped, False) == ("READY", "not_scanned")
    assert S.decide(err, True) == ("QUARANTINED", "not_verified") and S.decide(skipped, True) == ("QUARANTINED", "not_verified")  # never silently accepted
    assert isinstance(S.scanner_from_env({}), S.NoScanner) and isinstance(S.scanner_from_env({"UDI_SCAN_BACKEND": "clamd", "UDI_CLAMD_PORT": "1"}), S.ClamdScanner)
    with pytest.raises(ValueError):
        S.scanner_from_env({"UDI_SCAN_BACKEND": "magic"})

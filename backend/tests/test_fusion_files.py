import csv
import datetime as dt
import io
import zipfile

import pytest

from udi.connectors.fusion.files import (FileProblems, TemplateError, build_package, format_records, format_value, template_columns, validate_package,
                                         validate_template)

AP = {"kind": "fbdi", "code": "AP_INVOICES", "files": [
    {"name": "ApInvoicesInterface.csv", "columns": [
        {"name": "INVOICE_ID", "type": "integer", "required": True}, {"name": "INVOICE_NUM", "type": "string", "required": True, "max_length": 10},
        {"name": "INVOICE_DATE", "type": "date"}, {"name": "AMOUNT", "type": "number"}, {"name": "APPROVED", "type": "boolean"},
        {"name": "DESCRIPTION", "type": "string"}, {"name": "STATUS", "type": "string", "allowed": ["NEW", "HOLD"]}]},
    {"name": "ApInvoiceLinesInterface.csv", "columns": [{"name": "INVOICE_ID", "type": "integer", "required": True}, {"name": "LINE_NO", "type": "integer"}]}],
    "import": {"account": "fin$/payables$/import$", "job_name": "/oracle/apps/ess/financials/payables/invoices/transactions,APXIIMPT"}}
HDL = {"kind": "hdl", "code": "WORKER", "files": [{"name": "Worker.dat", "object": "Worker", "columns": [
    {"name": "SourceSystemOwner", "type": "string", "required": True}, {"name": "PersonNumber", "type": "string", "required": True},
    {"name": "StartDate", "type": "date"}]}], "import": {"account": "hcm/dataloader/import"}}


def rec(**o):
    return {"INVOICE_ID": 1, "INVOICE_NUM": "A-1", "INVOICE_DATE": "2026-12-31", "AMOUNT": "10.50", "APPROVED": True, "DESCRIPTION": "x", "STATUS": "NEW"} | o


# ------------------------------------------------------------------ template validation
def test_valid_templates_pass_and_expose_column_order():
    assert validate_template(AP) is AP and validate_template(HDL) is HDL
    assert template_columns(AP)[:3] == ["INVOICE_ID", "INVOICE_NUM", "INVOICE_DATE"] and template_columns(AP, "ApInvoiceLinesInterface.csv") == ["INVOICE_ID", "LINE_NO"]


@pytest.mark.parametrize("mutate,msg", [
    (lambda t: t.update(kind="xlsx"), "kind must be"),
    (lambda t: t.update(code="1bad"), "code must start"),
    (lambda t: t.update(files=[]), "non-empty"),
    (lambda t: t["files"][0].update(name="../evil.csv"), "simple file name"),
    (lambda t: t["files"][0].update(name="a.txt"), "ending in .csv"),
    (lambda t: t["files"][1].update(name="apinvoicesinterface.csv"), "duplicated"),
    (lambda t: t["files"][0]["columns"].append({"name": "invoice_id"}), "duplicated"),
    (lambda t: t["files"][0]["columns"][0].update(type="blob"), "type must be"),
    (lambda t: t["files"][0]["columns"][1].update(max_length=0), "max_length"),
    (lambda t: t["files"][0]["columns"][0].update(name="has space"), "name is invalid"),
    (lambda t: t["files"][0]["columns"][6].update(allowed=[]), "allowed"),
    (lambda t: t["import"].pop("account"), "import.account"),
    (lambda t: t["import"].pop("job_name"), "job_name"),
])
def test_template_validation_reports_each_problem(mutate, msg):
    import copy
    t = copy.deepcopy(AP)
    mutate(t)
    with pytest.raises(TemplateError, match=msg):
        validate_template(t)


def test_hdl_template_specific_rules_and_multiple_problems_are_all_listed():
    import copy
    t = copy.deepcopy(HDL)
    t["files"][0].pop("object"); t["files"][0]["operation"] = "UPSERT"; t["files"][0]["name"] = "w.csv"
    with pytest.raises(TemplateError) as e:
        validate_template(t)
    assert len(e.value.problems) == 3
    with pytest.raises(TemplateError, match="must be an object"):
        validate_template([])


# ------------------------------------------------------------------ value formatting
def test_value_formatting_rules():
    c = lambda **k: k  # noqa: E731
    assert format_value(c(type="date"), "2026-12-31") == "2026/12/31" and format_value(c(type="date"), dt.date(2026, 1, 2)) == "2026/01/02"
    assert format_value(c(type="date"), "2026/12/31") == "2026/12/31" and format_value(c(type="date", format="%d-%b-%Y"), "2026-12-31") == "31-Dec-2026"
    assert format_value(c(type="datetime"), dt.datetime(2026, 12, 31, 9, 5, 7)) == "2026/12/31 09:05:07" and format_value(c(type="datetime"), "2026-12-31") == "2026/12/31 00:00:00"
    assert format_value(c(type="integer"), "12") == "12" and format_value(c(type="integer"), 12.0) == "12"
    assert format_value(c(type="number"), "1E+2") == "100" and format_value(c(type="number"), "10.50") == "10.50" and format_value(c(type="number"), 0.1) == "0.1"
    assert [format_value(c(type="boolean"), v) for v in (True, "yes", 1, "N", "false", 0)] == ["Y", "Y", "Y", "N", "N", "N"]
    assert format_value(c(type="boolean", true_value="TRUE", false_value="FALSE"), "y") == "TRUE"
    assert format_value(c(), None) == "" and format_value(c(), "  ") == ""
    for typ, bad in (("integer", "1.5"), ("integer", "abc"), ("number", "NaN"), ("number", "Infinity"), ("date", "31/12/2026"), ("boolean", "maybe")):
        with pytest.raises(ValueError):
            format_value(c(type=typ), bad)


def test_error_messages_never_contain_the_value():
    for col, v in ((dict(type="integer"), "SECRET-123"), (dict(type="string", max_length=3), "SECRET-LONG"), (dict(type="string", allowed=["A"]), "SECRET"),
                   (dict(type="date"), "SECRET-DATE")):
        with pytest.raises(ValueError) as e:
            format_value(col, v)
        assert "SECRET" not in str(e.value)
    with pytest.raises(ValueError, match="required"):
        format_value(dict(required=True), "")


# ------------------------------------------------------------------ record formatting + packaging
def test_fbdi_format_and_package_no_header_quoting_order_and_deterministic_zip():
    f = format_records(AP, [rec(DESCRIPTION='he said "hi", ok'), rec(INVOICE_ID=2, INVOICE_NUM="B-2", AMOUNT=None, APPROVED="n")])
    csv_text = f.files["ApInvoicesInterface.csv"]
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert rows[0] == ["1", "A-1", "2026/12/31", "10.50", "Y", 'he said "hi", ok', "NEW"] and rows[1] == ["2", "B-2", "2026/12/31", "", "N", "x", "NEW"]
    assert "INVOICE_ID" not in csv_text  # FBDI csv has no header row
    z1, st = build_package(AP, [{"rows": 2, "files": f.files}])
    z2, _ = build_package(AP, [{"rows": 2, "files": f.files}])
    assert z1 == z2 and st["rows"] == 2 and st["files"] == {"ApInvoicesInterface.csv": 2}  # reproducible archive; empty lines-file omitted
    assert zipfile.ZipFile(io.BytesIO(z1)).namelist() == ["ApInvoicesInterface.csv"]


def test_multi_file_routing_and_chunk_concatenation_preserve_order():
    chunks = [format_records(AP, [rec(INVOICE_ID=i), {"INVOICE_ID": i, "LINE_NO": 1, "_f": "ApInvoiceLinesInterface.csv"}], file_field="_f") for i in (1, 2)]
    z, st = build_package(AP, [{"rows": c.rows, "files": c.files} for c in chunks])
    zf = zipfile.ZipFile(io.BytesIO(z))
    assert sorted(zf.namelist()) == ["ApInvoiceLinesInterface.csv", "ApInvoicesInterface.csv"] and st["files"] == {"ApInvoicesInterface.csv": 2, "ApInvoiceLinesInterface.csv": 2}
    assert [r[0] for r in csv.reader(io.StringIO(zf.read("ApInvoicesInterface.csv").decode()))] == ["1", "2"]
    with pytest.raises(FileProblems) as e:
        format_records(AP, [{"INVOICE_ID": 1, "_f": "Nope.csv"}], file_field="_f")
    assert "not in the template" in str(e.value)


def test_invalid_records_are_reported_with_row_and_column_and_nothing_is_produced():
    recs = [rec(), rec(INVOICE_ID="x", INVOICE_NUM="WAY-TOO-LONG-NUMBER"), rec(STATUS="WEIRD", INVOICE_DATE="31/12/2026"), rec(INVOICE_NUM="")]
    with pytest.raises(FileProblems) as e:
        format_records(AP, recs, first_row_number=101)
    got = {(p["row"], p["column"]) for p in e.value.problems}
    assert got == {(102, "INVOICE_ID"), (102, "INVOICE_NUM"), (103, "STATUS"), (103, "INVOICE_DATE"), (104, "INVOICE_NUM")}
    assert "SECRET" not in str(e.value)


def test_unknown_record_fields_are_reported_as_ignored_not_silently_written():
    f = format_records(AP, [rec(EXTRA_FIELD="LEAKED-VALUE", other=987654)])
    assert f.ignored_fields == {"EXTRA_FIELD", "other"}
    assert "LEAKED-VALUE" not in f.files["ApInvoicesInterface.csv"] and "987654" not in f.files["ApInvoicesInterface.csv"]
    assert format_records(AP, [{k.lower(): v for k, v in rec().items()}]).rows == 1  # column names match case-insensitively


def test_hdl_lines_metadata_operations_and_forbidden_characters():
    f = format_records(HDL, [{"SourceSystemOwner": "UDI", "PersonNumber": "100", "StartDate": "2026-01-15"},
                             {"SourceSystemOwner": "UDI", "PersonNumber": "200", "StartDate": "", "op": "delete"}], operation_field="op")
    z, st = build_package(HDL, [{"rows": f.rows, "files": f.files}])
    text = zipfile.ZipFile(io.BytesIO(z)).read("Worker.dat").decode()
    assert text.splitlines() == ["METADATA|Worker|SourceSystemOwner|PersonNumber|StartDate", "MERGE|Worker|UDI|100|2026/01/15", "DELETE|Worker|UDI|200|"]
    for bad in ("a|b", "line\nbreak"):
        with pytest.raises(FileProblems, match="pipe or line break"):
            format_records(HDL, [{"SourceSystemOwner": "UDI", "PersonNumber": bad}])
    with pytest.raises(FileProblems, match="must be one of"):
        format_records(HDL, [{"SourceSystemOwner": "UDI", "PersonNumber": "1", "op": "UPSERT"}], operation_field="op")


def test_validate_package_independently_catches_corruption():
    f = format_records(AP, [rec()])
    z, _ = build_package(AP, [{"rows": 1, "files": f.files}])
    assert validate_package(z, AP) == []
    assert "not a valid zip" in validate_package(b"garbage", AP)[0]["message"]

    def zipped(files):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as w:
            for n, d in files.items():
                w.writestr(n, d)
        return b.getvalue()
    assert "empty" in validate_package(zipped({}), AP)[0]["message"]
    assert "not part of the template" in validate_package(zipped({"evil.csv": "1"}), AP)[0]["message"]
    p = validate_package(zipped({"ApInvoicesInterface.csv": "1,2,3\n"}), AP)
    assert p[0]["message"] == "has 3 columns, the template defines 7"
    assert "UTF-8" in validate_package(zipped({"ApInvoicesInterface.csv": b"\xff\xfe"}), AP)[0]["message"]
    h = validate_package(zipped({"Worker.dat": "MERGE|Worker|a|b|c\n"}), HDL)
    assert "METADATA" in h[0]["message"]
    h2 = validate_package(zipped({"Worker.dat": "METADATA|Worker|a|b|c\nMERGE|Worker|only|two\nWEIRD|Worker|a|b|c\n"}), HDL)
    assert [x["row"] for x in h2] == [2, 3]


def test_package_size_limit_and_empty_chunks():
    f = format_records(AP, [rec(DESCRIPTION="y" * 500)])
    with pytest.raises(FileProblems, match="limit"):
        build_package(AP, [{"rows": 1, "files": f.files}], max_uncompressed=100)
    with pytest.raises(FileProblems, match="empty"):
        build_package(AP, [])

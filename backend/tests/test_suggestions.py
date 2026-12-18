"""Schema-aware mapping suggestions: the matching rules (unit) and the real flow (discover schemas -> suggest -> run)."""
import csv
from datetime import date

import pytest

from test_api import PW, V1, ctx, login, make_user  # noqa: F401
from udi.engine.expr import Expression
from udi.platform import suggestions as sg
from udi.platform.mapping_templates import sample_run


def F(name, type="string", nullable=True):
    return {"name": name, "type": type, "nullable": nullable}


def pairs(src, tgt, **kw):
    r = sg.suggest(src, tgt, **kw)
    return {x["target"]: x for x in r["suggestions"]}, r


# ---------------------------------------------------------------- unit: naming rules
def test_tokenising_handles_camel_case_acronyms_and_separators():
    assert sg.tokens("EmployeeID") == ["employee", "id"] and sg.tokens("emp_id") == ["emp", "id"]
    assert sg.tokens("HTTPCode") == ["http", "code"] and sg.tokens("first-name.v2") == ["first", "name", "v2"]


def test_each_tier_is_explained_and_banded():
    p, _ = pairs([F("salary"), F("FirstName"), F("dept"), F("adress")], [F("salary"), F("first_name"), F("Department"), F("address")])
    assert (p["salary"]["confidence"], p["salary"]["reason"]) == ("high", "same name")
    assert p["first_name"]["source"] == "FirstName" and p["first_name"]["confidence"] == "high" and "case or separators" in p["first_name"]["reason"]
    assert p["Department"]["source"] == "dept" and p["Department"]["confidence"] == "medium" and "dept = department" in p["Department"]["reason"]
    assert p["address"]["source"] == "adress" and p["address"]["reason"] == "very similar spelling"


@pytest.mark.parametrize("s,t", [("created_at", "updated_at"), ("customer_id", "customer_name"), ("billing_address", "shipping_address"),
                                 ("id", "customer_id"), ("start_date", "end_date"), ("phone", "email"), ("total", "tax")])
def test_look_alikes_that_mean_different_things_are_not_suggested(s, t):
    assert pairs([F(s)], [F(t)])[0] == {}


def test_partial_overlap_is_offered_only_as_low_confidence():
    p, _ = pairs([F("address")], [F("email_address")])
    assert p["email_address"]["confidence"] == "low" and "partly similar" in p["email_address"]["reason"]


def test_synonyms_and_first_last_name_forms():
    p, _ = pairs([F("surname"), F("given_name"), F("tel")], [F("last_name"), F("first_name"), F("phone")])
    assert p["last_name"]["source"] == "surname" and p["first_name"]["source"] == "given_name" and p["phone"]["source"] == "tel"


def test_one_source_feeds_one_target_and_the_stronger_pair_wins_deterministically():
    src, tgt = [F("name")], [F("Name"), F("name")]
    a = sg.suggest(src, tgt)
    assert [(x["target"], x["source"]) for x in a["suggestions"]] == [("name", "name")]  # exact beats case-insensitive
    assert [x["target"] for x in a["unmatched_targets"]] == ["Name"]
    assert sg.suggest(src, tgt) == a  # same input, same answer


def test_existing_mappings_are_left_alone_and_reported():
    r = sg.suggest([F("id"), F("name")], [F("id"), F("name")], existing=[{"target": "id", "expr": "int(id)"}, {"target": "x", "source": "name"}])
    assert [x["target"] for x in r["suggestions"]] == ["name"] and r["already_mapped"] == ["id"]
    assert "name" not in r["unused_sources"]  # already used by a mapping to x


def test_unmatched_required_targets_and_unused_sources_are_reported():
    r = sg.suggest([F("a"), F("zzz")], [F("a"), F("must_have", nullable=False), F("optional")])
    assert {u["target"]: u["required"] for u in r["unmatched_targets"]} == {"must_have": True, "optional": False}
    assert r["unused_sources"] == ["zzz"]


# ---------------------------------------------------------------- unit: types and conversions
def test_type_families():
    cases = {"integer": "integer", "BIGINT": "integer", "varchar(50)": "string", "TEXT": "string", "numeric(10, 2)": "number", "decimal": "number",
             "double precision": "number", "boolean": "boolean", "date": "date", "timestamp without time zone": "datetime", "datetime": "datetime",
             "blob": "unknown", "": "unknown", None: "unknown"}
    assert {k: sg.family(k) for k in cases} == cases


@pytest.mark.parametrize("stype,ttype,raw,expected", [
    ("string", "integer", "42", 42), ("string", "number", "3.5", 3.5), ("number", "integer", 7.9, 7), ("integer", "string", 5, "5"),
    ("string", "boolean", "yes", True), ("string", "date", "2026-03-04", date(2026, 3, 4)), ("date", "string", date(2026, 3, 4), "2026-03-04"),
])
def test_suggested_conversions_use_real_engine_functions_and_actually_work(stype, ttype, raw, expected):
    p, _ = pairs([F("v", stype)], [F("v", ttype)])
    expr = p["v"]["expr"]
    assert Expression(expr)({"v": raw}) == expected  # the formula parses with the real engine and produces the right value


def test_compatible_types_need_no_formula_and_impossible_ones_are_dropped():
    p, _ = pairs([F("n", "integer"), F("d", "date"), F("b", "boolean")], [F("n", "number"), F("d", "datetime"), F("b", "date")])
    assert "expr" not in p["n"] and "expr" not in p["d"]
    assert "b" not in p  # boolean -> date has no honest conversion
    p, _ = pairs([F("x", "unknown")], [F("x", "integer")])
    assert "expr" not in p["x"]  # unknown source type: no guessing at conversions


def test_conversion_warnings_are_honest():
    p, _ = pairs([F("n", "number"), F("s", "string"), F("d", "string"), F("e", "string", nullable=True)],
                 [F("n", "integer"), F("s", "integer"), F("d", "date"), F("e", "string", nullable=False)])
    assert "decimals are dropped" in p["n"]["warnings"]
    assert any("rejected" in w for w in p["s"]["warnings"]) and p["s"]["confidence"] != "high"  # a risky conversion is not 'high'
    assert any("YYYY-MM-DD" in w for w in p["d"]["warnings"])
    assert "the source can be empty but the target requires a value" in p["e"]["warnings"]


def test_a_field_name_that_cannot_appear_in_a_formula_gets_a_warning_not_a_broken_formula():
    p, _ = pairs([F("Order Total", "string")], [F("Order Total", "number")])
    r = p["Order Total"]
    assert "expr" not in r and any("cannot be used in a formula" in w for w in r["warnings"])


def test_limits():
    with pytest.raises(ValueError):
        sg.suggest([F(str(i)) for i in range(2001)], [])


def test_suggested_mappings_run_through_the_real_map_operator_into_the_target_shape():
    src = [F("emp_id", "integer"), F("FirstName"), F("dept"), F("salary", "string"), F("hired", "string"), F("junk")]
    tgt = [F("EmployeeId", "integer"), F("first_name"), F("Department"), F("salary", "number"), F("hired", "date"), F("note")]
    r = sg.suggest(src, tgt)
    maps = [{"target": x["target"], **({"expr": x["expr"]} if "expr" in x else {"source": x["source"]})} for x in r["suggestions"]]
    out = sample_run(maps, False, [{"emp_id": 1, "FirstName": "Ann", "dept": "Eng", "salary": "5000.5", "hired": "2024-01-31", "junk": "x"}])
    assert out["rejected"] == [] and out["output"] == [{"EmployeeId": 1, "first_name": "Ann", "Department": "Eng", "salary": 5000.5, "hired": date(2024, 1, 31)}]


# ---------------------------------------------------------------- API + real discovery
def test_endpoint_permissions_and_validation(ctx):
    admin = login(ctx)
    body = {"source_fields": [F("a")], "target_fields": [F("a")]}
    assert ctx.client.post(f"{V1}/flows/mapping-suggestions", json=body).status_code == 401
    _, viewer = make_user(ctx, admin, "v@acme.com", "Viewer")
    assert ctx.client.post(f"{V1}/flows/mapping-suggestions", json=body, headers=viewer).status_code == 403
    _, des = make_user(ctx, admin, "d@acme.com", "Designer")
    r = ctx.client.post(f"{V1}/flows/mapping-suggestions", json=body, headers=des)
    assert r.status_code == 200 and r.json()["suggestions"][0]["confidence"] == "high"
    for bad in ({"source_fields": [{"type": "x"}], "target_fields": []}, {"source_fields": [{"name": ""}], "target_fields": []},
                {"source_fields": [{"name": "x" * 201}], "target_fields": []}, {"source_fields": [{"name": "ok", "type": 5}], "target_fields": []}):
        assert ctx.client.post(f"{V1}/flows/mapping-suggestions", json=bad, headers=des).status_code == 422
    assert ctx.client.post(f"{V1}/flows/mapping-suggestions", json={"source_fields": [{"name": "a"}] * 2001, "target_fields": []}, headers=des).status_code == 422


def test_discover_both_schemas_suggest_apply_and_run_for_real(ctx):
    admin = login(ctx)
    assert ctx.client.post(f"{V1}/connections", json={"code": "files", "name": "Files", "connector_type": "csv"}, headers=admin).status_code == 201
    for e, d in (("DEV", ctx.dev), ("TEST", ctx.test)):
        assert ctx.client.put(f"{V1}/connections/files/environments/{e}", json={"settings": {"base_dir": str(d)}}, headers=admin).status_code == 200
    with open(ctx.dev / "people.csv", "w", newline="") as f:
        csv.writer(f).writerows([["emp_id", "FirstName", "dept", "salary"], ["1", "Ann", "Eng", "5000"], ["2", "Bob", "Ops", "4000.5"]])
    with open(ctx.dev / "hr_target.csv", "w", newline="") as f:  # a pre-existing target layout (header + one example row so types can be inferred)
        csv.writer(f).writerows([["EmployeeId", "first_name", "Department", "salary", "comment"], ["9", "Zed", "X", "1.5", "n/a"]])
    disc = lambda obj: ctx.client.post(f"{V1}/connections/files/discover", json={"environment": "DEV", "object": obj}, headers=admin).json()["fields"]
    src, tgt = disc("people.csv"), disc("hr_target.csv")
    r = ctx.client.post(f"{V1}/flows/mapping-suggestions", json={"source_fields": src, "target_fields": tgt}, headers=admin).json()
    by = {x["target"]: x for x in r["suggestions"]}
    assert {k: v["source"] for k, v in by.items()} == {"EmployeeId": "emp_id", "first_name": "FirstName", "Department": "dept", "salary": "salary"}
    assert [u["target"] for u in r["unmatched_targets"]] == ["comment"]
    maps = [{"target": x["target"], **({"expr": x["expr"]} if "expr" in x else {"source": x["source"]})} for x in r["suggestions"]]
    run = ctx.client.post(f"{V1}/mapping-templates/test", json={"mappings": maps, "rows": [{"emp_id": "1", "FirstName": "Ann", "dept": "Eng", "salary": "5000"}]}, headers=admin).json()
    assert run["rejected"] == [] and run["output"][0]["first_name"] == "Ann" and run["output"][0]["EmployeeId"] in ("1", 1)

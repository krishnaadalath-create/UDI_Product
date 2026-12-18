"""Schema-aware mapping suggestions: deterministic, explainable, no data access.

Given the SOURCE fields feeding a Map step and the TARGET fields it should produce, propose `source -> target` mappings.
Every suggestion carries the reason and a confidence band, so a person can judge it; nothing here is learned or guessed
from data. Rules, in order of strength:

  1. identical name                                   score 1.00  "same name"
  2. same name ignoring case / separators / camelCase 0.95        "same name apart from case or separators"
  3. same after expanding a short curated list of abbreviations 0.88 ("dept" = "department", "qty" = "quantity", ...)
  4. partly similar name (shares a meaningful word) 0.60-0.74 (always 'low'); a near-identical spelling 0.80; below 0.60 nothing.

Types are normalised to families (integer, number, string, boolean, date, datetime, unknown). A compatible pair needs
nothing; a convertible pair gets a formula using the engine's own functions (int/float/str/bool/to_date/format_date),
with a warning when the conversion can lose information or assumes a format; an incompatible pair is dropped. Each
target gets at most one source and each source at most one target (strongest pairs first), so two targets are never
silently fed from the same field. Targets that already have a mapping are left alone and reported. Generated formulas
are parsed with the real expression engine before they are returned."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from udi.engine.expr import ExprError, Expression

MAX_FIELDS = 2000
THRESHOLD = 0.60

# Deliberately small and conservative. Each entry maps an abbreviation to the word it stands for.
ABBREVIATIONS = {
    "id": "identifier", "num": "number", "no": "number", "nbr": "number", "qty": "quantity", "amt": "amount", "addr": "address",
    "dept": "department", "emp": "employee", "mgr": "manager", "desc": "description", "tel": "phone", "ph": "phone", "mob": "mobile",
    "dob": "birthdate", "dt": "date", "ts": "timestamp", "cust": "customer", "acct": "account", "org": "organization",
    "pct": "percent", "fname": "firstname", "lname": "lastname", "zip": "postal", "pc": "postal", "ccy": "currency", "cur": "currency",
    "yr": "year", "mth": "month", "cd": "code", "nm": "name", "ref": "reference", "txn": "transaction", "inv": "invoice",
}
_SYN_GROUPS = [{"firstname", "givenname", "forename"}, {"lastname", "surname", "familyname"}, {"phone", "telephone", "mobile"},
               {"postal", "postcode", "zipcode"}, {"email", "mail", "emailaddress"}]

# Words too common to prove two fields are the same thing (after abbreviation expansion).
GENERIC = {"identifier", "name", "date", "number", "code", "at", "on", "type", "value", "key", "flag", "status", "time", "text", "the", "of", "is", "has"}

_SPLIT = re.compile(r"[^A-Za-z0-9]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")  # usable inside a formula


def tokens(name: str) -> list[str]:
    parts = [p for chunk in _SPLIT.split(_CAMEL.sub("_", name)) for p in chunk.split("_") if p]
    return [p.lower() for p in parts]


def _expand(toks: list[str]) -> list[str]:
    out = [ABBREVIATIONS.get(t, t) for t in toks]
    if len(out) >= 2 and out[0] in ("first", "last", "given", "family") and out[1] == "name":
        out = [out[0] + "name"] + out[2:]
    return out


def _canon(word: str) -> str:
    for g in _SYN_GROUPS:
        if word in g:
            return sorted(g)[0]
    return word


def family(t: str | None) -> str:
    s = (t or "").lower()
    if not s:
        return "unknown"
    if "bool" in s or s in ("bit",):
        return "boolean"
    if "timestamp" in s or "datetime" in s:
        return "datetime"
    if s.startswith("date"):
        return "date"
    if any(k in s for k in ("int", "serial")) and "point" not in s:
        return "integer"
    if any(k in s for k in ("num", "dec", "float", "double", "real", "money", "number")):
        return "number"
    if any(k in s for k in ("char", "text", "string", "clob", "uuid", "json", "xml")):
        return "string"
    return "unknown"


# (source family, target family) -> (formula template, warning). None template = assign directly.
_CONVERT: dict[tuple[str, str], tuple[str | None, str | None]] = {
    ("integer", "number"): (None, None),
    ("number", "integer"): ("int({s})", "decimals are dropped"),
    ("string", "integer"): ("int({s})", "rows that are not whole numbers will be rejected"),
    ("string", "number"): ("float({s})", "rows that are not numbers will be rejected"),
    ("integer", "string"): ("str({s})", None), ("number", "string"): ("str({s})", None), ("boolean", "string"): ("str({s})", None),
    ("date", "string"): ("format_date({s})", "written as YYYY-MM-DD"), ("datetime", "string"): ("format_date({s})", "written as YYYY-MM-DD (time is dropped)"),
    ("string", "boolean"): ("bool({s})", "only 1/true/yes/y/t read as true"),
    ("string", "date"): ("to_date({s})", "assumes the text is YYYY-MM-DD; other formats will be rejected"),
    ("datetime", "date"): (None, "time of day is dropped by the target"),
    ("date", "datetime"): (None, None),
}


@dataclass
class Fld:
    name: str
    type: str = "string"
    nullable: bool = True

    @property
    def fam(self) -> str:
        return family(self.type)


def _name_score(s: str, t: str) -> tuple[float, str]:
    if s == t:
        return 1.0, "same name"
    ts, tt = tokens(s), tokens(t)
    if ts and ts == tt:
        return 0.95, "same name apart from case or separators"
    es, et = [_canon(x) for x in _expand(ts)], [_canon(x) for x in _expand(tt)]
    if es and es == et:
        return 0.88, "same name after expanding abbreviations (" + " ".join(ts) + " = " + " ".join(tt) + ")"
    a, b = set(es), set(et)
    jac = len(a & b) / len(a | b) if a and b else 0.0
    ratio = difflib.SequenceMatcher(None, "".join(es), "".join(et)).ratio()
    meaningful = (a & b) - GENERIC  # evidence needs a shared word that says WHAT the field is, not just "id", "date", "at"...
    if meaningful and jac >= 0.34:
        return round(min(0.74, 0.6 + 0.3 * jac), 3), "partly similar name (shares: " + ", ".join(sorted(meaningful)) + ")"
    if ratio >= 0.85 and len(es) == len(et):  # a typo or minor spelling difference, e.g. adress / address
        return round(min(0.8, ratio * 0.85), 3), "very similar spelling"
    return 0.0, ""


def _band(score: float) -> str:
    return "high" if score >= 0.9 else "medium" if score >= 0.75 else "low"


def _row(s: Fld, t: Fld, score: float, why: str) -> dict | None:
    warnings: list[str] = []
    expr = None
    sf, tf = s.fam, t.fam
    if sf != "unknown" and tf != "unknown" and sf != tf:
        conv = _CONVERT.get((sf, tf))
        if conv is None:
            return None  # e.g. date -> boolean: no honest conversion exists
        tmpl, warn = conv
        if tmpl:
            if _IDENT.match(s.name):
                expr = tmpl.format(s=s.name)
                try:
                    Expression(expr)
                except ExprError:
                    return None
            else:
                warnings.append(f"needs {sf} -> {tf} conversion but '{s.name}' cannot be used in a formula; rename it or add the formula yourself")
        if warn:
            warnings.append(warn)
    if s.nullable and not t.nullable:
        warnings.append("the source can be empty but the target requires a value")
    conf = score - (0.15 if expr and "reject" in " ".join(warnings) else 0.0)
    out = {"target": t.name, "source": s.name, "score": round(score, 3), "confidence": _band(conf), "reason": why,
           "source_type": s.type, "target_type": t.type, "warnings": warnings}
    if expr:
        out["expr"] = expr
        out["reason"] += f"; converted {sf} -> {tf}"
    return out


def suggest(source: list[dict], target: list[dict], existing: list[dict] | None = None) -> dict:
    if len(source) > MAX_FIELDS or len(target) > MAX_FIELDS:
        raise ValueError(f"at most {MAX_FIELDS} fields per side")
    src = [Fld(**{k: v for k, v in f.items() if k in ("name", "type", "nullable")}) for f in source]
    tgt = [Fld(**{k: v for k, v in f.items() if k in ("name", "type", "nullable")}) for f in target]
    mapped = {m.get("target") for m in (existing or []) if m.get("target")}
    used_src = {m.get("source") for m in (existing or []) if "source" in m}
    free_t = [t for t in tgt if t.name not in mapped]
    cands: list[tuple[float, int, int, dict]] = []
    for ti, t in enumerate(free_t):
        for si, s in enumerate(src):
            score, why = _name_score(s.name, t.name)
            if score < THRESHOLD:
                continue
            r = _row(s, t, score, why)
            if r:
                cands.append((score, ti, si, r))
    cands.sort(key=lambda c: (-c[0], c[1], c[2]))  # strongest first; ties by field order so the result is stable
    taken_t: set[int] = set()
    taken_s: set[int] = set()
    out = []
    for score, ti, si, r in cands:
        if ti in taken_t or si in taken_s:
            continue
        taken_t.add(ti); taken_s.add(si)
        out.append(r)
    order = {t.name: i for i, t in enumerate(tgt)}
    out.sort(key=lambda r: order[r["target"]])
    sug_t = {r["target"] for r in out}
    sug_s = {r["source"] for r in out}
    return {
        "suggestions": out,
        "unmatched_targets": [{"target": t.name, "type": t.type, "required": not t.nullable} for t in free_t if t.name not in sug_t],
        "unused_sources": [s.name for s in src if s.name not in sug_s and s.name not in used_src],
        "already_mapped": sorted(mapped & {t.name for t in tgt}),
        "summary": {"high": sum(r["confidence"] == "high" for r in out), "medium": sum(r["confidence"] == "medium" for r in out),
                    "low": sum(r["confidence"] == "low" for r in out)},
    }

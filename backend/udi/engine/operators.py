"""Streaming node operators. Each takes upstream record iterators and yields records.

Memory model: map/filter/union/validate/route/lookup-main/join-left stream record by record.
Bounded-state operators (documented): join/lookup index the *right/ref* input; aggregate holds one
entry per group; dedupe holds one entry per distinct key."""
from __future__ import annotations

import re
from datetime import datetime
from itertools import chain
from typing import Any, Callable, Iterator

from udi.engine.expr import Expression, ExprError

Rec = dict[str, Any]


class StopIntegration(Exception):
    """A validation rule with action=stop fired."""


class PipelineContext:
    def __init__(self, key_fields: list[str] | None = None):
        self.pending_errors: list[dict] = []
        self.key_fields = key_fields or []
        self.source_counts: dict[str, int] = {}

    def error(self, node_id: str, rec: Rec, code: str, message: str, field: str | None = None,
              severity: str = "error") -> None:
        # Key fields are named in target terms, but errors can occur upstream of the field that defines them (e.g. a
        # mapping error happens on the *source* record). Use the key parts that exist; else the first value.
        parts = [str(rec.get(k)) for k in self.key_fields if k in rec]
        key = "|".join(parts) if parts else (str(next(iter(rec.values()))) if rec else "")
        self.pending_errors.append(dict(node_id=node_id, record_key=key, field=field, code=code,
                                        severity=severity, message=message, payload=rec))


def op_filter(up: Iterator[Rec], cond: str, ctx: PipelineContext, nid: str) -> Iterator[Rec]:
    e = Expression(cond)
    for r in up:
        try:
            ok = e(r)
        except ExprError as ex:
            ctx.error(nid, r, "FILTER_EVAL", str(ex))
            continue
        if ok:
            yield r


def op_map(up: Iterator[Rec], cfg: dict, ctx: PipelineContext, nid: str) -> Iterator[Rec]:
    compiled: list[tuple[str, Callable[[Rec], Any]]] = []
    for m in cfg.get("mappings", []):
        if "expr" in m:
            compiled.append((m["target"], Expression(m["expr"])))
        elif "source" in m:
            src = m["source"]
            compiled.append((m["target"], (lambda s: lambda r: r[s] if s in r else (_ for _ in ()).throw(
                ExprError(f"unknown field '{s}'")))(src)))
        else:
            compiled.append((m["target"], (lambda c: lambda r: c)(m.get("const"))))
    keep = cfg.get("keep_unmapped", False)
    for r in up:
        out: Rec = dict(r) if keep else {}
        try:
            for tgt, fn in compiled:
                out[tgt] = fn(r)
        except ExprError as ex:
            ctx.error(nid, r, "MAP_EVAL", str(ex))
            continue
        yield out


def _key(rec: Rec, fields: list[str]):
    k = tuple(rec.get(f) for f in fields)
    return None if any(v in (None, "") for v in k) else k


def _merge(left: Rec, right: Rec, prefix: str) -> Rec:
    out = dict(left)
    for k, v in right.items():
        out[prefix + k if k in left else k] = v
    return out


def op_join(left: Iterator[Rec], right: Iterator[Rec], cfg: dict) -> Iterator[Rec]:
    jt, prefix = cfg.get("type", "inner"), cfg.get("right_prefix", "right_")
    lk, rk = cfg["left_keys"], cfg["right_keys"]
    index: dict[tuple, list[int]] = {}
    rrows: list[Rec] = []
    rcols: list[str] = list(cfg.get("right_columns", []))
    for r in right:  # right side is materialised (bounded-state operator)
        for c in r:
            if c not in rcols:
                rcols.append(c)
        k = _key(r, rk)
        rrows.append(r)
        if k is not None:
            index.setdefault(k, []).append(len(rrows) - 1)
    matched: set[int] = set()
    lcols: list[str] = []
    for l in left:
        for c in l:
            if c not in lcols:
                lcols.append(c)
        k = _key(l, lk)
        hits = index.get(k, []) if k is not None else []
        if hits:
            for i in hits:
                matched.add(i)
                yield _merge(l, rrows[i], prefix)
        elif jt in ("left", "full"):
            yield _merge(l, {c: None for c in rcols}, prefix)
    if jt in ("right", "full"):
        for i, r in enumerate(rrows):
            if i not in matched:
                yield _merge({c: None for c in lcols}, r, prefix)


def op_lookup(main: Iterator[Rec], ref: Iterator[Rec], cfg: dict, ctx: PipelineContext, nid: str):
    keys, rkeys = cfg["keys"], cfg["ref_keys"]
    fields = cfg.get("fields") or []  # [{"ref": "name", "as": "dept_name"}]
    index: dict[tuple, Rec] = {}
    for r in ref:
        k = _key(r, rkeys)
        if k is not None and k not in index:  # first reference row wins
            index[k] = r
    for m in main:
        k = _key(m, keys)
        hit = index.get(k) if k is not None else None
        if hit is None and cfg.get("on_miss", "null") == "reject":
            ctx.error(nid, m, "LOOKUP_MISS", f"no reference row for {k}")
            continue
        out = dict(m)
        for f in fields:
            out[f.get("as", f["ref"])] = None if hit is None else hit.get(f["ref"])
        yield out


REF_BATCH = 500  # main records per reference query (and per prefetch for exists-rules)


def _batches(up: Iterator[Rec], n: int) -> Iterator[list[Rec]]:
    buf: list[Rec] = []
    for r in up:
        buf.append(r)
        if len(buf) >= n:
            yield buf
            buf = []
    if buf:
        yield buf


def op_lookup_ref(main: Iterator[Rec], ref, cfg: dict, ctx: PipelineContext, nid: str) -> Iterator[Rec]:
    """Lookup against a connection reference (a database table/view/query is asked per batch of records; files are indexed once). Record order is kept.
    on_miss: null (fields become empty) | reject | default (fields get `default`); on_multiple: first | reject (ambiguous reference data)."""
    keys = cfg["keys"]
    fields = cfg.get("fields") or []
    on_miss, on_multiple = cfg.get("on_miss", "null"), cfg.get("on_multiple", "first")
    for batch in _batches(main, int(cfg.get("batch_size") or REF_BATCH)):
        raw = [tuple(r.get(k) for k in keys) for r in batch]
        found = ref.rows_for(raw)
        for m, k in zip(batch, raw):
            nk = ref.norm(k)
            hits = found.get(nk, []) if nk is not None else []
            if not hits:
                if on_miss == "reject":
                    ctx.error(nid, m, "LOOKUP_MISS", f"no reference row for {', '.join(f'{a}={b}' for a, b in zip(keys, k))}")
                    continue
                out = dict(m)
                for f in fields:
                    out[f.get("as") or f["ref"]] = f.get("default") if on_miss == "default" else None
                yield out
                continue
            if len(hits) > 1 and on_multiple == "reject":
                ctx.error(nid, m, "LOOKUP_AMBIGUOUS", f"{len(hits)} reference rows match {', '.join(f'{a}={b}' for a, b in zip(keys, k))}")
                continue
            hit = hits[0]
            out = dict(m)
            for f in fields:
                out[f.get("as") or f["ref"]] = hit.get(f["ref"], next((v for kk, v in hit.items() if kk.lower() == str(f["ref"]).lower()), None))
            yield out


def op_union(inputs: list[Iterator[Rec]], cfg: dict) -> Iterator[Rec]:
    peeked, cols = [], list(cfg.get("columns", []))
    for it in inputs:
        first = next(it, None)
        peeked.append((first, it))
        if first is not None:
            for c in first:
                if c not in cols:
                    cols.append(c)
    for first, it in peeked:
        if first is None:
            continue
        for r in chain([first], it):
            yield {c: r.get(c) for c in cols}


_AGG = {
    "count": lambda vs: len(vs),
    "sum": lambda vs: sum(float(v) for v in vs if v not in (None, "")),
    "min": lambda vs: min((float(v) for v in vs if v not in (None, "")), default=None),
    "max": lambda vs: max((float(v) for v in vs if v not in (None, "")), default=None),
    "avg": lambda vs: (lambda x: sum(x) / len(x) if x else None)([float(v) for v in vs if v not in (None, "")]),
}


def op_aggregate(up: Iterator[Rec], cfg: dict) -> Iterator[Rec]:
    gb, aggs = cfg.get("group_by", []), cfg["aggregations"]
    groups: dict[tuple, list[Rec]] = {}
    for r in up:
        groups.setdefault(tuple(r.get(g) for g in gb), []).append(r)
    for k, rows in groups.items():
        out = dict(zip(gb, k))
        for a in aggs:
            out[a["target"]] = _AGG[a["func"]]([r.get(a.get("field")) for r in rows]) \
                if a["func"] != "count" else len(rows)
        yield out


def op_dedupe(up: Iterator[Rec], cfg: dict) -> Iterator[Rec]:
    seen: set = set()
    for r in up:
        k = tuple(r.get(f) for f in cfg["keys"])
        if k in seen:
            continue
        seen.add(k)
        yield r


REF_RULES = ("exists", "not_exists")


def rule_fields(rule: dict) -> list[str]:
    f = rule.get("fields") or ([rule["field"]] if rule.get("field") else [])
    return [str(x) for x in f]


def _check_ref_rule(rule: dict, r: Rec, ref, found: dict) -> str | None:
    fs = rule_fields(rule)
    vals = tuple(r.get(f) for f in fs)
    nk = ref.norm(vals)
    if nk is None:  # an empty key is the job of a "required" rule, not of a reference check
        return None
    hit = bool(found.get(nk))
    label = ", ".join(f"{f}={v}" for f, v in zip(fs, vals))
    if rule["kind"] == "exists" and not hit:
        return f"{label} not found in {rule.get('reference', {}).get('object', 'the reference')}"
    if rule["kind"] == "not_exists" and hit:
        return f"{label} already exists in {rule.get('reference', {}).get('object', 'the reference')}"
    return None


def _check_rule(rule: dict, r: Rec) -> str | None:
    kind, f, v = rule["kind"], rule.get("field"), None
    v = r.get(f) if f else None
    empty = v is None or v == ""
    if kind == "required":
        return None if not empty else f"{f} is required"
    if empty and kind != "expr":
        return None
    if kind == "regex":
        return None if re.fullmatch(rule["pattern"], str(v)) else f"{f} does not match {rule['pattern']}"
    if kind == "allowed":
        return None if v in rule["values"] else f"{f} not in allowed values"
    if kind == "maxlen":
        return None if len(str(v)) <= rule["max"] else f"{f} longer than {rule['max']}"
    if kind == "type":
        try:
            {"integer": int, "number": float,
             "date": lambda s: datetime.strptime(s, rule.get("format", "%Y-%m-%d"))}[rule["type"]](v)
            return None
        except (ValueError, TypeError):
            return f"{f} is not a valid {rule['type']}"
    if kind == "expr":
        try:
            return None if Expression(rule["expr"])(r) else rule.get("message", f"rule failed: {rule['expr']}")
        except ExprError as ex:
            return str(ex)
    raise ValueError(f"unknown rule kind {kind}")


def op_validate(up: Iterator[Rec], cfg: dict, ctx: PipelineContext, nid: str, refs: dict | None = None) -> Iterator[Rec]:
    """refs: {rule index: Reference} for exists / not_exists rules; those are answered for a whole batch of records at once."""
    rules = cfg.get("rules", [])
    refs = refs or {}
    for batch in (_batches(up, REF_BATCH) if refs else ([r] for r in up)):
        found = {i: ref.rows_for([tuple(r.get(f) for f in rule_fields(rules[i])) for r in batch]) for i, ref in refs.items()}
        yield from _validate_batch(batch, rules, refs, found, ctx, nid)


def _validate_batch(batch: list[Rec], rules: list[dict], refs: dict, found: dict, ctx: PipelineContext, nid: str) -> Iterator[Rec]:
    for r in batch:
        reject = False
        for i, rule in enumerate(rules):
            msg = _check_ref_rule(rule, r, refs[i], found[i]) if rule.get("kind") in REF_RULES else _check_rule(rule, r)
            if msg is None:
                continue
            sev, action = rule.get("severity", "error"), rule.get("action", "reject")
            ctx.error(nid, r, rule.get("code", f"VALIDATION_{rule['kind'].upper()}"), rule.get("message") or msg,
                      rule.get("field") or (rule_fields(rule) or [None])[0], sev)
            if action == "stop":
                raise StopIntegration(msg)
            if sev == "error" and action == "reject":
                reject = True
        if not reject:
            yield r


def op_route(up: Iterator[Rec], cfg: dict, port: str | None) -> Iterator[Rec]:
    routes = [(x["name"], Expression(x["condition"])) for x in cfg.get("routes", [])]
    exclusive = cfg.get("mode", "first") == "first"
    for r in up:
        matched = []
        for name, e in routes:
            try:
                if e(r):
                    matched.append(name)
                    if exclusive:
                        break
            except ExprError:
                continue
        if (port == "default" and not matched) or port in matched:
            yield r

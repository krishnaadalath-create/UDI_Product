"""Mapping templates: validation, checksums, sample evaluation, and usage. Pure logic (the API wraps it).

A template version is an immutable list of field mappings (same shape as a map node: target + exactly one of source / expr / const).
A map node that was built from a template carries `template_ref: {code, version}`; the mappings themselves are COPIED into the node,
so the engine and published flow versions never depend on a template changing (decision #47)."""
from __future__ import annotations

import hashlib
import json
import re

from udi.engine.expr import Expression, ExprError
from udi.engine.operators import PipelineContext, op_map

MAX_MAPPINGS = 500
MAX_TEST_ROWS = 50
FORMAT = "udi-mapping-template/1"
CODE_RE = re.compile(r"^[a-z][a-z0-9_\-]{1,63}$")


class TemplateInvalid(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def normalise(mappings: object) -> list[dict]:
    """Validate and return the canonical list. Raises TemplateInvalid with every problem found (not just the first)."""
    probs: list[str] = []
    if not isinstance(mappings, list) or not mappings:
        raise TemplateInvalid(["a template needs at least one mapping"])
    if len(mappings) > MAX_MAPPINGS:
        raise TemplateInvalid([f"at most {MAX_MAPPINGS} mappings"])
    out, seen = [], set()
    for i, m in enumerate(mappings, 1):
        where = f"mapping {i}"
        if not isinstance(m, dict):
            probs.append(f"{where}: must be an object")
            continue
        tgt = m.get("target")
        if not isinstance(tgt, str) or not tgt.strip() or len(tgt) > 200 or any(ord(c) < 32 for c in tgt):
            probs.append(f"{where}: target field name is required (max 200 characters)")
            continue
        tgt = tgt.strip()
        where = f"mapping {i} ({tgt})"
        if tgt in seen:
            probs.append(f"{where}: target '{tgt}' is mapped more than once")
        seen.add(tgt)
        kinds = [k for k in ("source", "expr", "const") if k in m]
        if len(kinds) != 1:
            probs.append(f"{where}: give exactly one of source, expr or const")
            continue
        k = kinds[0]
        if k == "source":
            if not isinstance(m["source"], str) or not m["source"].strip():
                probs.append(f"{where}: source field name is required")
                continue
            out.append({"target": tgt, "source": m["source"].strip()})
        elif k == "expr":
            if not isinstance(m["expr"], str) or not m["expr"].strip():
                probs.append(f"{where}: expression is empty")
                continue
            try:
                Expression(m["expr"])
            except ExprError as e:
                probs.append(f"{where}: {e}")
                continue
            out.append({"target": tgt, "expr": m["expr"].strip()})
        else:
            if isinstance(m["const"], (dict, list)):
                probs.append(f"{where}: a constant must be a simple value")
                continue
            out.append({"target": tgt, "const": m["const"]})
    if probs:
        raise TemplateInvalid(probs)
    return out


def checksum(mappings: list[dict], keep_unmapped: bool) -> str:
    return hashlib.sha256(json.dumps({"m": mappings, "k": bool(keep_unmapped)}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def required_fields(mappings: list[dict]) -> list[str]:
    """Source fields the template expects to find in its input."""
    need: set[str] = set()
    for m in mappings:
        if "source" in m:
            need.add(m["source"])
        elif "expr" in m:
            need |= Expression(m["expr"]).fields()
    return sorted(need)


def sample_run(mappings: list[dict], keep_unmapped: bool, rows: list[dict]) -> dict:
    """Run the REAL map operator over sample rows (no connection, nothing written)."""
    if len(rows) > MAX_TEST_ROWS:
        raise TemplateInvalid([f"at most {MAX_TEST_ROWS} sample rows"])
    ctx = PipelineContext()
    out = list(op_map(iter(rows), {"mappings": mappings, "keep_unmapped": keep_unmapped}, ctx, "template"))
    return {"output": out, "rejected": [{"message": e["message"], "input": e["payload"]} for e in ctx.pending_errors],
            "rows_in": len(rows), "rows_out": len(out)}


def diff(old: list[dict], new: list[dict]) -> dict:
    a, b = {m["target"]: m for m in old}, {m["target"]: m for m in new}
    return {"added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)), "changed": sorted(k for k in set(a) & set(b) if a[k] != b[k])}


def refs_in(definition: dict) -> list[dict]:
    """[{node, code, version, mappings, keep_unmapped}] for every map node that carries a template_ref."""
    out = []
    for n in (definition or {}).get("nodes", []):
        if isinstance(n, dict) and n.get("type") == "map":
            c = n.get("config") or {}
            r = c.get("template_ref")
            if isinstance(r, dict):
                out.append({"node": n.get("id"), "code": r.get("code"), "version": r.get("version"),
                            "mappings": c.get("mappings", []), "keep_unmapped": bool(c.get("keep_unmapped", False))})
    return out

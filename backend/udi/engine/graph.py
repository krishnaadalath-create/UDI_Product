"""Integration graph model and validation. Source -> ... -> Target, executed as a DAG."""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Optional

from pydantic import BaseModel, Field

from udi.engine.expr import Expression, ExprError
from udi.sdk import ConnectorRegistry

NODE_TYPES = {"source", "map", "filter", "join", "lookup", "union", "aggregate", "dedupe",
              "validate", "route", "target"}


class Node(BaseModel):
    id: str
    type: str
    config: dict[str, Any] = Field(default_factory=dict)


class Edge(BaseModel):
    source: str
    target: str
    source_port: Optional[str] = None  # route output name
    target_port: Optional[str] = None  # join: left/right; lookup: main/ref


class Flow(BaseModel):
    code: str
    version: int = 1
    nodes: list[Node]
    edges: list[Edge]
    chunk_size: int = 5000
    fail_fast: bool = False  # False => a failed target does not stop independent targets

    def node(self, node_id: str) -> Node:
        return next(n for n in self.nodes if n.id == node_id)

    def inputs(self, node_id: str) -> list[Edge]:
        return [e for e in self.edges if e.target == node_id]

    def targets(self) -> list[Node]:
        return [n for n in self.nodes if n.type == "target"]


def topological_order(flow: Flow) -> list[str]:
    indeg = {n.id: 0 for n in flow.nodes}
    adj: dict[str, list[str]] = defaultdict(list)
    for e in flow.edges:
        adj[e.source].append(e.target)
        indeg[e.target] += 1
    q = deque(sorted(i for i, d in indeg.items() if d == 0))
    order = []
    while q:
        i = q.popleft()
        order.append(i)
        for j in adj[i]:
            indeg[j] -= 1
            if indeg[j] == 0:
                q.append(j)
    if len(order) != len(flow.nodes):
        raise ValueError("cycle detected")
    return order


def ancestors(flow: Flow, node_id: str) -> set[str]:
    seen: set[str] = set()
    stack = [node_id]
    while stack:
        for e in flow.inputs(stack.pop()):
            if e.source not in seen:
                seen.add(e.source)
                stack.append(e.source)
    return seen


def subflow(flow: Flow, node_id: str) -> Flow:
    """The node plus everything upstream of it (what a preview of that node needs)."""
    keep = ancestors(flow, node_id) | {node_id}
    return flow.model_copy(update={"nodes": [n for n in flow.nodes if n.id in keep],
                                   "edges": [e for e in flow.edges if e.source in keep and e.target in keep]})


def validate_flow(flow: Flow, registry: ConnectorRegistry | None = None, partial: bool = False) -> list[str]:
    """Return a list of human-readable problems; empty list means publishable.
    partial=True validates a sub-graph for previewing: no target is required, the (single) terminal node may
    have no outputs, and sinks are never opened so target connection/object are not required."""
    errs: list[str] = []
    ids = [n.id for n in flow.nodes]
    if len(ids) != len(set(ids)):
        errs.append("duplicate node ids")
        return errs
    idset = set(ids)
    for n in flow.nodes:
        if n.type not in NODE_TYPES:
            errs.append(f"{n.id}: unknown node type '{n.type}'")
    for e in flow.edges:
        if e.source not in idset or e.target not in idset:
            errs.append(f"edge {e.source}->{e.target} references unknown node")
    if errs:
        return errs
    try:
        topological_order(flow)
    except ValueError:
        return ["graph contains a cycle"]

    outs = defaultdict(list)
    for e in flow.edges:
        outs[e.source].append(e)
    if not any(n.type == "source" for n in flow.nodes):
        errs.append("flow needs at least one source")
    if not flow.targets() and not partial:
        errs.append("flow needs at least one target")

    for n in flow.nodes:
        ins, cfg = flow.inputs(n.id), n.config
        t = n.type
        if t == "source":
            if ins:
                errs.append(f"{n.id}: source cannot have inputs")
            for k in ("connection", "object"):
                if not cfg.get(k):
                    errs.append(f"{n.id}: config.{k} required")
        elif t == "target":
            if outs[n.id]:
                errs.append(f"{n.id}: target cannot have outputs")
            if len(ins) != 1:
                errs.append(f"{n.id}: target needs exactly one input")
            for k in ("connection", "object"):
                if not cfg.get(k) and not partial:
                    errs.append(f"{n.id}: config.{k} required")
        else:
            if not outs[n.id] and not partial:
                errs.append(f"{n.id}: dead end (no path to a target)")
            if t in ("join", "lookup"):
                ports = sorted(e.target_port or "" for e in ins)
                from_conn = t == "lookup" and bool(cfg.get("reference"))
                want = ["main"] if from_conn else (["left", "right"] if t == "join" else ["main", "ref"])
                if ports != want:
                    errs.append(f"{n.id}: {t} needs inputs on ports {want}, got {ports}" + (" (its reference is read from a connection, so the ref port stays empty)" if from_conn and "ref" in ports else ""))
                lk = cfg.get("left_keys") or cfg.get("keys")
                rk = cfg.get("right_keys") or cfg.get("ref_keys") or ((cfg.get("reference") or {}).get("key_columns") if from_conn else None)
                if not lk or not rk or len(lk) != len(rk):
                    errs.append(f"{n.id}: key lists must be present and equal length")
                if from_conn:
                    errs += _reference_problems(f"{n.id}", cfg["reference"])
                    if cfg.get("on_miss", "null") not in ("null", "reject", "default") or cfg.get("on_multiple", "first") not in ("first", "reject"):
                        errs.append(f"{n.id}: on_miss must be null, reject or default; on_multiple first or reject")
                if t == "join" and cfg.get("type", "inner") not in ("inner", "left", "right", "full"):
                    errs.append(f"{n.id}: invalid join type")
            elif t == "union":
                if len(ins) < 2:
                    errs.append(f"{n.id}: union needs >= 2 inputs")
            elif len(ins) != 1:
                errs.append(f"{n.id}: {t} needs exactly one input")
            if t == "validate":
                for i, rule in enumerate(cfg.get("rules", [])):
                    if rule.get("kind") in ("exists", "not_exists"):
                        fs = rule.get("fields") or ([rule["field"]] if rule.get("field") else [])
                        ref = rule.get("reference") or {}
                        errs += _reference_problems(f"{n.id} rule {i + 1}", ref)
                        if not fs or len(fs) != len(ref.get("key_columns") or []):
                            errs.append(f"{n.id} rule {i + 1}: give the record field(s) and the same number of reference key_columns")
            if t == "route":
                names = {r.get("name") for r in cfg.get("routes", [])}
                for e in outs[n.id]:
                    if e.source_port not in names and e.source_port != "default":
                        errs.append(f"{n.id}: edge uses unknown route port '{e.source_port}'")
        # expression compile checks
        for expr in _expressions(n):
            try:
                Expression(expr)
            except ExprError as ex:
                errs.append(f"{n.id}: {ex}")

    # every source must reach a target
    for n in flow.nodes:
        if n.type == "source" and not outs[n.id] and not partial:
            errs.append(f"{n.id}: source feeds nothing")
    if registry:
        for n in flow.nodes:  # reference connections of lookups and exists-rules must exist and be readable too
            specs = [n.config["reference"]] if n.type == "lookup" and n.config.get("reference") else \
                [r["reference"] for r in n.config.get("rules", []) if n.type == "validate" and r.get("kind") in ("exists", "not_exists") and r.get("reference")]
            for ref in specs:
                c = ref.get("connection")
                if c and not registry.has_connection(c):
                    errs.append(f"{n.id}: unknown reference connection '{c}'")
                elif c and not registry.capabilities_for(c).can_read:
                    errs.append(f"{n.id}: reference connection '{c}' cannot be read")
        for n in flow.nodes:
            if n.type in ("source", "target") and n.config.get("connection"):
                c = n.config["connection"]
                if not registry.has_connection(c):
                    errs.append(f"{n.id}: unknown connection '{c}'")
                    continue
                caps = registry.capabilities_for(c)
                if n.type == "source" and not caps.can_read:
                    errs.append(f"{n.id}: connector '{caps.connector_type}' cannot read")
                if n.type == "target" and not caps.can_write and not partial:
                    errs.append(f"{n.id}: connector '{caps.connector_type}' cannot write")
                if n.type == "target" and not caps.idempotency:
                    errs.append(f"{n.id}: warning-level: connector lacks idempotency; retries may duplicate"
                                if n.config.get("require_idempotency") else "")
    return [e for e in errs if e]


def _reference_problems(where: str, ref: dict) -> list[str]:
    if not isinstance(ref, dict):
        return [f"{where}: reference must be an object"]
    out = []
    if not ref.get("connection"):
        out.append(f"{where}: reference.connection required")
    if not ref.get("object"):
        out.append(f"{where}: reference.object required (a table or view name, a name for the query, or a file)")
    if not ref.get("key_columns") and "key_columns" in ref:
        out.append(f"{where}: reference.key_columns must not be empty")
    opts = ref.get("options") or {}
    if opts.get("query") is not None and not str(opts["query"]).strip():
        out.append(f"{where}: reference query is empty")
    return out


def _expressions(n: Node) -> list[str]:
    c, out = n.config, []
    if n.type == "source" and c.get("where"):
        out.append(c["where"])
    if n.type == "filter" and c.get("condition"):
        out.append(c["condition"])
    if n.type == "map":
        out += [m["expr"] for m in c.get("mappings", []) if m.get("expr")]
    if n.type == "route":
        out += [r["condition"] for r in c.get("routes", []) if r.get("condition")]
    if n.type == "validate":
        out += [r["expr"] for r in c.get("rules", []) if r.get("kind") == "expr" and r.get("expr")]
    return out

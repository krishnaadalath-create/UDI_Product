"""Preview: run the REAL pipeline operators over a bounded sample of the sources. Never opens a sink, never writes,
never creates a run. Same operator code as execution, so a preview cannot drift from what a run would produce.

Sampling model
  * "main" sources are capped at `source_rows` raw records.
  * "reference" sources (those feeding a join's right port or a lookup's ref port) are read up to the much larger
    `reference_rows`, because joining against a truncated reference set gives misleading empty matches.
  * Every source reports rows_read / truncated, and the result carries warnings when sampling can affect what the
    user sees (joins/lookups/aggregates/dedupe over a truncated source)."""
from __future__ import annotations

import datetime as dt
import decimal
import time
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Iterator

from udi.engine import operators as ops
from udi.engine.executor import _Pipeline
from udi.engine.graph import Flow, subflow, validate_flow
from udi.sdk import ConnectorError, ConnectorRegistry

DEFAULT_SOURCE_ROWS = 1000
MAX_SOURCE_ROWS = 10_000
DEFAULT_REFERENCE_ROWS = 50_000
MAX_ERRORS_RETURNED = 100


class PreviewInvalid(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class PreviewDeadline(Exception):
    pass


@dataclass
class PreviewResult:
    node: str
    columns: list[str]
    rows: list[dict]
    rows_returned: int
    more_rows: bool  # the node produced more than `limit` rows from the sample
    rows_in_sample: int  # rows the node produced from the whole sample (not just those returned)
    rejected: int  # records dropped by filters-with-errors / validation / mapping errors in the sample
    errors: list[dict]
    errors_total: int
    sources: dict[str, dict]
    warnings: list[str]
    timed_out: bool
    elapsed_ms: int
    projected_to_target_columns: bool = False
    extra: dict = field(default_factory=dict)


def _jsonable(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return v if v == v and v not in (float("inf"), float("-inf")) else str(v)
    if isinstance(v, (dt.date, dt.datetime, dt.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        return f"<{len(v)} bytes>"
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    return str(v)


def reference_sources(flow: Flow) -> set[str]:
    """Source ids that reach a join/lookup through its right/ref port."""
    from udi.engine.graph import ancestors
    out: set[str] = set()
    for n in flow.nodes:
        if n.type in ("join", "lookup"):
            port = "right" if n.type == "join" else "ref"
            for e in flow.inputs(n.id):
                if e.target_port == port:
                    out |= {a for a in ancestors(flow, e.source) | {e.source} if flow.node(a).type == "source"}
    return out


class _PreviewPipeline(_Pipeline):
    def __init__(self, flow, registry, ctx, *, source_rows, reference_rows, deadline, refs):
        super().__init__(flow, registry, ctx)
        self.source_rows, self.reference_rows, self.deadline, self.refs = source_rows, reference_rows, deadline, refs
        self.stats: dict[str, dict] = {}

    def _source(self, nid: str, cfg: dict) -> Iterator[dict]:
        cap = self.reference_rows if nid in self.refs else self.source_rows
        st = self.stats.setdefault(nid, {"rows_read": 0, "truncated": False, "role": "reference" if nid in self.refs else "main",
                                         "cap": cap})
        conn = self.registry.open(cfg["connection"])
        self.opened.append(conn)
        where = ops.Expression(cfg["where"]) if cfg.get("where") else None
        batch_size = max(1, min(cap + 1, 200))  # small batches: the deadline is checked between them
        for batch in conn.read(cfg["object"], batch_size=batch_size, options=cfg.get("options")):
            if time.monotonic() > self.deadline:
                raise PreviewDeadline()
            for r in batch.records:
                if st["rows_read"] >= cap:  # one record beyond the cap proves the source has more
                    st["truncated"] = True
                    return
                st["rows_read"] += 1
                if where:
                    try:
                        if not where(r):
                            continue
                    except ops.ExprError as ex:
                        self.ctx.error(nid, r, "SOURCE_FILTER_EVAL", str(ex))
                        continue
                yield r


def preview_node(flow: Flow, registry: ConnectorRegistry, node_id: str, *, limit: int = 50,
                 source_rows: int = DEFAULT_SOURCE_ROWS, reference_rows: int = DEFAULT_REFERENCE_ROWS,
                 timeout_s: float = 20.0) -> PreviewResult:
    """Preview what `node_id` would emit. For a target node: what would be written (its input, projected to the
    target's `columns`). Raises PreviewInvalid with human-readable problems if the upstream graph is not valid."""
    if node_id not in {n.id for n in flow.nodes}:
        raise PreviewInvalid([f"unknown node '{node_id}'"])
    limit = max(1, min(limit, 200))
    source_rows = max(1, min(source_rows, MAX_SOURCE_ROWS))
    reference_rows = max(source_rows, min(reference_rows, 200_000))

    node = flow.node(node_id)
    target_cols: list[str] | None = None
    if node.type == "target":
        ins = flow.inputs(node_id)
        if len(ins) != 1:
            raise PreviewInvalid([f"{node_id}: target needs exactly one input"])
        target_cols = node.config.get("columns") or None
        if not target_cols and node.config.get("connection") and registry.has_connection(node.config["connection"]):
            target_cols = _connector_columns(registry, node.config)  # e.g. a Fusion FBDI template defines the columns
        stream_edge, key_fields = ins[0], node.config.get("key")
        sub = subflow(flow, stream_edge.source)
    else:
        stream_edge, key_fields = None, None
        sub = subflow(flow, node_id)
    problems = validate_flow(sub, registry, partial=True)
    if problems:
        raise PreviewInvalid(problems)

    start = time.monotonic()
    ctx = ops.PipelineContext(key_fields)
    sub = sub.model_copy(update={"chunk_size": 1000})
    pipe = _PreviewPipeline(sub, registry, ctx, source_rows=source_rows, reference_rows=reference_rows,
                            deadline=start + timeout_s, refs=reference_sources(sub))
    timed_out, rows, more, total = False, [], False, 0
    try:
        stream = pipe.stream(stream_edge.source, stream_edge.source_port) if stream_edge else pipe.stream(node_id)
        taken = list(islice(stream, limit + 1))
        more, rows, total = len(taken) > limit, taken[:limit], len(taken)
        # drain the rest of the sample so errors/rejections are counted over the whole sample, not just the first rows
        for _ in stream:
            total += 1
            if time.monotonic() > start + timeout_s:
                raise PreviewDeadline()
    except PreviewDeadline:
        timed_out = True
    except ConnectorError as e:
        raise PreviewInvalid([f"{e.code}: {e}"]) from e
    except OSError as e:  # connector let a raw I/O error through: still a user-facing problem, never a 500
        raise PreviewInvalid([f"cannot read source: {type(e).__name__}"]) from e
    except ops.StopIntegration as e:
        ctx.error(node_id, {}, "STOP", f"a validation rule with action=stop fired: {e}")
    finally:
        pipe.close()

    if target_cols:  # show exactly what the sink would receive: ONLY the configured columns, in that order
        cols = list(target_cols)
        rows = [{c: r.get(c) for c in cols} for r in rows]
    else:
        cols = []
        for r in rows:
            for c in r:
                if c not in cols:
                    cols.append(c)
    errs = ctx.pending_errors
    rejected = sum(1 for e in errs if e["severity"] == "error")
    warnings = _warnings(sub, pipe.stats, node_id, timed_out)
    return PreviewResult(
        node=node_id, columns=cols, rows=[{k: _jsonable(v) for k, v in r.items()} for r in rows],
        rows_returned=len(rows), more_rows=more, rows_in_sample=total, rejected=rejected,
        errors=[{**{k: e[k] for k in ("node_id", "record_key", "field", "code", "severity", "message")},
                 "payload": _jsonable(e.get("payload"))} for e in errs[:MAX_ERRORS_RETURNED]],
        errors_total=len(errs), sources=pipe.stats, warnings=warnings, timed_out=timed_out,
        elapsed_ms=int((time.monotonic() - start) * 1000), projected_to_target_columns=bool(target_cols))


def _connector_columns(registry: ConnectorRegistry, cfg: dict) -> list[str] | None:
    """Ask the target connector for a fixed column list, if it has one. Opens no network connection for the built-ins."""
    try:
        conn = registry.open(cfg["connection"])
    except ConnectorError:
        return None
    try:
        fn = getattr(conn, "target_columns", None)
        return fn(cfg["object"], cfg.get("options")) if fn else None
    except ConnectorError as e:
        raise PreviewInvalid([f"{cfg['object']}: {e}"]) from e
    finally:
        conn.close()


def _warnings(sub: Flow, stats: dict[str, dict], node_id: str, timed_out: bool) -> list[str]:
    w: list[str] = []
    if timed_out:
        w.append("Preview hit its time limit; results are partial.")
    truncated = [k for k, v in stats.items() if v["truncated"]]
    if truncated:
        w.append(f"Sampled: only the first rows of {', '.join(sorted(truncated))} were read, so counts are not totals.")
    types = {n.type for n in sub.nodes}
    if truncated and types & {"join", "lookup"}:
        refs = [k for k in truncated if stats[k]["role"] == "reference"]
        if refs:
            w.append(f"Reference side {', '.join(sorted(refs))} exceeded the reference sample size: "
                     "unmatched rows may be caused by sampling, not by the data.")
        else:
            w.append("Join/lookup preview uses a sample of the main input; matches are computed against the full "
                     "reference side (up to its cap).")
    if truncated and types & {"aggregate", "dedupe"}:
        w.append("Aggregates and de-duplication are computed over the sample only.")
    return w

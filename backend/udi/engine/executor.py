"""Execution engine.

Each target is executed as an independent pipeline over its ancestor sub-graph (sources are
re-read per target). This trades extra source reads for: streaming/bounded memory, independent
failure isolation, and independent resume/retry per target.

Delivery is at-least-once made effectively-once by: per-chunk idempotency keys, connector
reconcile() before every write, and checkpoints committed only after the write is confirmed."""
from __future__ import annotations

import logging
from itertools import islice
from typing import Iterator

from udi.engine import operators as ops
from udi.engine.graph import Flow, topological_order, validate_flow
from udi.engine.reference import Reference
from udi.engine.store import Store
from udi.sdk import ConnectorError, ConnectorRegistry

log = logging.getLogger("udi.executor")


class FlowInvalid(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class ExecutionResult:
    def __init__(self, run_id: str, status: str, targets: dict[str, dict]):
        self.run_id, self.status, self.targets = run_id, status, targets

    def __repr__(self) -> str:
        return f"<ExecutionResult {self.status} {({k: v['status'] for k, v in self.targets.items()})}>"


class _Pipeline:
    def __init__(self, flow: Flow, registry: ConnectorRegistry, ctx: ops.PipelineContext):
        self.flow, self.registry, self.ctx = flow, registry, ctx
        self.opened: list = []

    def close(self) -> None:
        for c in self.opened:
            try:
                c.close()
            except Exception:  # noqa: BLE001 - never mask the primary failure
                log.exception("connector close failed")

    def stream(self, nid: str, port: str | None = None) -> Iterator[dict]:
        n, cfg = self.flow.node(nid), self.flow.node(nid).config
        ins = self.flow.inputs(nid)

        def up(e) -> Iterator[dict]:
            return self.stream(e.source, e.source_port)

        t = n.type
        if t == "source":
            return self._source(nid, cfg)
        if t == "map":
            return ops.op_map(up(ins[0]), cfg, self.ctx, nid)
        if t == "filter":
            return ops.op_filter(up(ins[0]), cfg["condition"], self.ctx, nid)
        if t == "join":
            by = {e.target_port: e for e in ins}
            return ops.op_join(up(by["left"]), up(by["right"]), cfg)
        if t == "lookup":
            by = {e.target_port: e for e in ins}
            if cfg.get("reference"):  # reference read straight from a connection (table / view / query / file), keyed per batch where the connector can
                ref = Reference(self.registry, {**cfg["reference"], "key_columns": cfg.get("ref_keys") or cfg["reference"].get("key_columns")}, self.opened, nid)
                return ops.op_lookup_ref(up(by["main"]), ref, cfg, self.ctx, nid)
            return ops.op_lookup(up(by["main"]), up(by["ref"]), cfg, self.ctx, nid)
        if t == "union":
            return ops.op_union([up(e) for e in ins], cfg)
        if t == "aggregate":
            return ops.op_aggregate(up(ins[0]), cfg)
        if t == "dedupe":
            return ops.op_dedupe(up(ins[0]), cfg)
        if t == "validate":
            refs = {i: Reference(self.registry, rule["reference"], self.opened, f"{nid} rule {i + 1}")
                    for i, rule in enumerate(cfg.get("rules", [])) if rule.get("kind") in ops.REF_RULES}
            return ops.op_validate(up(ins[0]), cfg, self.ctx, nid, refs)
        if t == "route":
            return ops.op_route(up(ins[0]), cfg, port)
        raise ValueError(f"cannot stream node type {t}")

    def _source(self, nid: str, cfg: dict) -> Iterator[dict]:
        conn = self.registry.open(cfg["connection"])
        self.opened.append(conn)
        where = ops.Expression(cfg["where"]) if cfg.get("where") else None
        for batch in conn.read(cfg["object"], batch_size=self.flow.chunk_size, options=cfg.get("options")):
            for r in batch.records:
                self.ctx.source_counts[nid] = self.ctx.source_counts.get(nid, 0) + 1
                if where:
                    try:
                        if not where(r):
                            continue
                    except ops.ExprError as ex:
                        self.ctx.error(nid, r, "SOURCE_FILTER_EVAL", str(ex))
                        continue
                yield r


class Interrupted(Exception):
    """Cooperative interruption observed between chunks. kind: PAUSE | CANCEL | STOP (worker shutdown)."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class Executor:
    def __init__(self, registry: ConnectorRegistry, store: Store, should_stop=None):
        self.registry, self.store, self.should_stop = registry, store, should_stop

    def prepare(self, flow: Flow, **run_meta) -> str:
        """Validate and persist a QUEUED run bound to this exact flow version. Does not execute."""
        problems = validate_flow(flow, self.registry)
        if problems:
            raise FlowInvalid(problems)
        return self.store.create_run(flow.code, flow.version, flow.model_dump_json(),
                                     [t.id for t in flow.targets()], status="QUEUED", **run_meta)

    def run(self, flow: Flow, **run_meta) -> ExecutionResult:
        """prepare + execute in the calling thread (tests, scripts). Production uses prepare + a worker."""
        return self.execute(self.prepare(flow, **run_meta))

    def resume(self, run_id: str, only_targets: list[str] | None = None) -> ExecutionResult:
        return self.execute(run_id, only_targets)

    def execute(self, run_id: str, only: list[str] | None = None) -> ExecutionResult:
        """Run (or resume/retry) targets that are not SUCCEEDED, from their last committed checkpoints, using
        the exact flow version stored with the run. Honors pause / cancel / worker-stop between chunks."""
        flow = Flow.model_validate_json(self.store.flow_json(run_id))
        self.store.set_run_status(run_id, "RUNNING")
        return self._execute(run_id, flow, only)

    def _signal(self, rid: str) -> str | None:
        if self.should_stop and self.should_stop():
            return "STOP"
        ctl = self.store.control(rid)
        return ctl if ctl in ("PAUSE", "CANCEL") else None

    def _execute(self, rid: str, flow: Flow, only: list[str] | None) -> ExecutionResult:
        order = topological_order(flow)
        status = self.store.target_status(rid)
        stop = False
        interrupted: str | None = None
        for t in [i for i in order if flow.node(i).type == "target"]:
            if status[t]["status"] == "SUCCEEDED" or (only is not None and t not in only):
                continue
            if stop:
                self.store.set_target(rid, t, status="SKIPPED", error="fail_fast: earlier target failed")
                continue
            try:
                interrupted = self._signal(rid)
                if interrupted:
                    raise Interrupted(interrupted)
                self._run_target(rid, flow, t)
                self.store.set_target(rid, t, status="SUCCEEDED")
            except Interrupted as i:
                interrupted = i.kind
                self.store.set_target(rid, t, status={"PAUSE": "PAUSED", "CANCEL": "CANCELLED"}.get(i.kind, "PENDING"))
                break
            except Exception as ex:  # noqa: BLE001 - isolate; recorded, never silent
                log.error("target %s failed: %s", t, ex)
                self.store.set_target(rid, t, status="FAILED", error=f"{type(ex).__name__}: {ex}")
                stop = flow.fail_fast
        if interrupted:
            if interrupted == "PAUSE":
                self.store.mark_unfinished_targets(rid, "PAUSED")
                overall = "PAUSED"
            elif interrupted == "CANCEL":
                self.store.mark_unfinished_targets(rid, "CANCELLED")
                self.store.set_control(rid, None)
                overall = "CANCELLED"
            else:  # worker is shutting down: leave the run to be redelivered and resumed from checkpoints
                self.store.mark_unfinished_targets(rid, "PENDING")
                overall = "QUEUED"
            self.store.set_run_status(rid, overall)
            return ExecutionResult(rid, overall, self.store.target_status(rid))
        final = self.store.target_status(rid)
        sts = {v["status"] for v in final.values()}
        overall = "SUCCEEDED" if sts == {"SUCCEEDED"} else \
            "FAILED" if "SUCCEEDED" not in sts else "PARTIAL_SUCCESS"
        self.store.set_run_status(rid, overall)
        return ExecutionResult(rid, overall, final)

    def _run_target(self, rid: str, flow: Flow, tid: str) -> None:
        tcfg = flow.node(tid).config
        self.store.bump_attempt(rid, tid)
        last = self.store.last_checkpoint(rid, tid)
        ctx = ops.PipelineContext(tcfg.get("key"))
        pipe = _Pipeline(flow, self.registry, ctx)
        sink = self.registry.open(tcfg["connection"])
        caps = sink.capabilities()
        wopts = {"columns": tcfg.get("columns"), "mode": tcfg.get("write_mode", "overwrite"), "run_id": rid, "target_id": tid, "chunk_size": flow.chunk_size,
                 **(tcfg.get("options") or {})}  # target options flow to the connector; run/target ids identify durable state
        retries = int(tcfg.get("retries", 2))
        try:
            sink.prepare_write(tcfg["object"])
            stream = pipe.stream(flow.inputs(tid)[0].source, flow.inputs(tid)[0].source_port)
            seq = 0
            while True:
                chunk = list(islice(stream, flow.chunk_size))
                errs, ctx.pending_errors = ctx.pending_errors, []
                if not chunk and not errs:
                    break
                if seq <= last:  # already committed in a previous attempt: skip, discard its errors
                    seq += 1
                    if not chunk:
                        break
                    continue
                key = f"{rid}:{tid}:{seq}"
                written = len(chunk)
                if chunk:
                    res = self._write_confirmed(sink, caps, tcfg["object"], chunk, key,
                                                {**wopts, "first_chunk": seq == 0}, retries)
                    if res is not None and res.rejected:  # rows the TARGET refused: recorded like any other row error, the rest were written
                        for rj in res.rejected:
                            i = rj.get("index")
                            rec = chunk[i] if isinstance(i, int) and 0 <= i < len(chunk) else {}
                            ctx.error(tid, rec, str(rj.get("code") or "TARGET_REJECTED"), str(rj.get("message") or "rejected by the target"), rj.get("field"))
                        errs, ctx.pending_errors = errs + ctx.pending_errors, []
                        written = len(chunk) - len(res.rejected)
                failed = sum(1 for e in errs if e["severity"] == "error")
                self.store.commit_chunk(rid, tid, seq, sum(ctx.source_counts.values()), written, failed, errs)
                seq += 1
                sig = self._signal(rid)  # checkpoint is durable, so stopping here loses nothing
                if sig:
                    raise Interrupted(sig)
                if not chunk:
                    break
            sink.finalize_write(tcfg["object"], options=wopts)  # all chunks are durable: publish (idempotent on resume)
        finally:
            pipe.close()
            sink.close()

    @staticmethod
    def _write_confirmed(sink, caps, obj, chunk, key, wopts, retries):
        """-> the WriteResult, or None when a prior attempt already landed (its per-row rejects, if any, were not recorded then: see KNOWN_ISSUES)."""
        attempt = 0
        while True:
            if caps.idempotency and sink.reconcile(obj, key) is True:
                return None  # a prior attempt landed but its checkpoint did not: do NOT write again
            try:
                return sink.write(obj, chunk, idempotency_key=key, options=wopts)
            except ConnectorError as ex:
                attempt += 1
                if not ex.retryable or attempt > retries:
                    raise
                log.warning("retryable write failure (%s), attempt %d", ex.code, attempt)

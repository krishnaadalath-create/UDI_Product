// Feeds the designer's field drop-downs. For the selected step it reads (discovers, never reads rows) the fields of every source behind it, works out what reaches
// each input (fieldFlow.ts), and finds the columns of the target a Map step writes to. Each connection + object + settings is discovered once per environment and
// kept, so moving between steps is instant; a change to the settings that shape the fields (query text, sheet, record path...) fetches again after a short pause.
import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "./api";
import { allInputFields, inputFields, upstreamSourceIds, type FieldInfo, type FlowGraph, type SourceFields } from "./fieldFlow";
import { downstreamOf, type NodeType } from "./flowModel";
import type { PickerColumn } from "./objectSearch";
import type { Listing } from "./components/Pickers";

export interface FieldCtx {
  /** The fields arriving at the selected step: on `port` (join: left / right, lookup: main / ref), "*" = all inputs together, none = its only input. */
  input: (port?: string) => Listing<PickerColumn>;
  /** The columns of the table / file the selected step writes to (a Map: the target after it; a Target: its own). */
  target: Listing<PickerColumn>;
}

type Entry = { state: "loading" | "ok" | "err"; fields?: FieldInfo[]; error?: string };
type Need = { key: string; connection: string; object: string; options: Record<string, unknown> };

const EMPTY: Listing<PickerColumn> = { items: [], error: null, loading: false };
const NONE: FieldCtx = { input: () => EMPTY, target: EMPTY };
const SHAPES_FIELDS_NOT = ["columns", "order_by"];  // choosing columns or an order does not change which fields the object has

/** What identifies a source or target for discovery; null while it is not set up enough to ask (no connection / object, or an empty SQL query). */
function needOf(env: string, cfg: Record<string, unknown>): Need | null {
  const connection = String(cfg.connection ?? ""), object = String(cfg.object ?? "");
  const options = Object.fromEntries(Object.entries((cfg.options as Record<string, unknown> | undefined) ?? {}).filter(([k]) => !SHAPES_FIELDS_NOT.includes(k)));
  if (!env || !connection || !object) return null;
  if ((options.source_type === "query" || options.query !== undefined) && !String(options.query ?? "").trim()) return null;
  return { key: `${env}|${connection}|${object}|${JSON.stringify(options)}`, connection, object, options };
}

export function useFieldContext(graph: FlowGraph, env: string, selId: string | null): FieldCtx {
  const [store, setStore] = useState<Record<string, Entry>>({});
  const asked = useRef(new Set<string>());
  const sel = graph.nodes.find((n) => n.id === selId);

  // what to discover for the selected step
  const needs = useMemo(() => {
    const out: { id: string; need: Need | null; role: "source" | "target" }[] = [];
    if (!sel) return out;
    for (const id of upstreamSourceIds(graph, sel.id)) out.push({ id, need: needOf(env, graph.nodes.find((n) => n.id === id)!.config), role: "source" });
    let targetId: string | null = null;
    if (sel.type === "target") targetId = sel.id;
    else if (sel.type === "map") { const d = downstreamOf({ nodes: graph.nodes, edges: graph.edges.map((e) => ({ source: e.source, target: e.target })) }, sel.id); if (d.kind === "target") targetId = d.node; }
    if (targetId) out.push({ id: targetId, need: needOf(env, graph.nodes.find((n) => n.id === targetId)!.config), role: "target" });
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [JSON.stringify(graph), env, selId]);

  const todo = needs.filter((n) => n.need && !asked.current.has(n.need.key)).map((n) => n.need!);
  const todoKey = todo.map((n) => n.key).join("\n");
  useEffect(() => {
    if (!todo.length) return;
    const timer = setTimeout(() => {
      for (const n of todo) {
        if (asked.current.has(n.key)) continue;
        asked.current.add(n.key);
        setStore((s) => ({ ...s, [n.key]: { state: "loading" } }));
        api<{ fields: FieldInfo[] }>(`/connections/${n.connection}/discover`, { method: "POST", body: { environment: env, object: n.object, options: n.options } })
          .then((r) => setStore((s) => ({ ...s, [n.key]: { state: "ok", fields: r.fields } })))
          .catch((e) => setStore((s) => ({ ...s, [n.key]: { state: "err", error: (e as Error).message } })));
      }
    }, 450);  // a pause, so typing a SQL query or a file name does not ask for every keystroke
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [todoKey, env]);

  return useMemo<FieldCtx>(() => {
    if (!sel) return NONE;
    const entryOf = (n: Need | null): Entry | "pending" | null => (n ? store[n.key] ?? "pending" : null);
    const sources: SourceFields = {};
    let loading = false;
    for (const n of needs.filter((x) => x.role === "source")) {
      const e = entryOf(n.need);
      if (e === "pending" || e?.state === "loading") loading = true;
      else if (e?.state === "err") sources[n.id] = { ok: false, reason: `the fields of source '${n.id}' could not be read in ${env}: ${e.error}` };
      else if (e?.state === "ok") sources[n.id] = { ok: true, fields: e.fields ?? [] };
      // no entry: the source is not set up yet; fieldFlow says so
    }
    const asList = (r: ReturnType<typeof inputFields>): Listing<PickerColumn> =>
      loading ? { items: [], error: null, loading: true } : r.ok ? { items: r.fields, error: null, loading: false } : { items: [], error: null, loading: false, info: r.reason.charAt(0).toUpperCase() + r.reason.slice(1) + "." };
    const input = (port?: string) => (port === "*" ? asList(allInputFields(graph, sel.id, sources)) : asList(inputFields(graph, sel.id, port, sources)));

    const t = needs.find((x) => x.role === "target");
    let target: Listing<PickerColumn> = { items: [], error: null, loading: false, info: sel.type === "map" ? "Connect this step to a target to list the target's fields." : undefined };
    if (t) {
      const e = entryOf(t.need);
      target = !t.need ? { items: [], error: null, loading: false, info: `Choose the connection and table / file of target '${t.id}' to list its fields.` }
        : e === "pending" || e?.state === "loading" ? { items: [], error: null, loading: true }
        : e?.state === "err" ? { items: [], error: null, loading: false, info: `Target '${t.id}' has no field list in ${env} (${e.error}).` }
        : { items: e?.fields ?? [], error: null, loading: false };
    }
    return { input, target };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [store, needs, env, selId, JSON.stringify(graph)]);
}

/** A graph for the resolver from the designer's React Flow state. */
export function toFlowGraph(nodes: { id: string; data: { nodeType: NodeType; config: Record<string, unknown> } }[],
  edges: { source: string; target: string; sourceHandle?: string | null; targetHandle?: string | null }[]): FlowGraph {
  return { nodes: nodes.map((n) => ({ id: n.id, type: n.data.nodeType, config: n.data.config })),
    edges: edges.map((e) => ({ source: e.source, target: e.target, sourcePort: e.sourceHandle ?? null, targetPort: e.targetHandle ?? null })) };
}

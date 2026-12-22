// Which field names reach each step of a flow, so the designer can offer them in drop-downs (a Map's source field, a Join's keys, an Aggregate's group by...).
// Pure functions: the source steps' own fields are given in (the designer discovers them from the connection), everything after that is worked out here, the way
// the engine (backend/udi/engine/operators.py) changes field names step by step. Anything that cannot be known says why, instead of guessing.
import type { NodeType } from "./flowModel";

export interface FieldInfo { name: string; type?: string }
export type Fields = { ok: true; fields: FieldInfo[] } | { ok: false; reason: string };
export interface FlowGraph {
  nodes: { id: string; type: NodeType; config: Record<string, unknown> }[];
  edges: { source: string; target: string; sourcePort?: string | null; targetPort?: string | null }[];
}
/** The fields of each source step, by node id (discovered from its connection). Missing = not known (yet). */
export type SourceFields = Record<string, Fields | undefined>;

const MAX_DEPTH = 40;
const ok = (fields: FieldInfo[]): Fields => ({ ok: true, fields });
const no = (reason: string): Fields => ({ ok: false, reason });
const names = (v: unknown): string[] => (Array.isArray(v) ? v.map((x) => String(x ?? "").trim()).filter(Boolean) : typeof v === "string" ? v.split(",").map((s) => s.trim()).filter(Boolean) : []);

/** Appends fields whose name is not there yet (exact match: field names are case-sensitive in records). */
function addNew(into: FieldInfo[], more: FieldInfo[]): FieldInfo[] {
  const seen = new Set(into.map((f) => f.name));
  for (const f of more) if (!seen.has(f.name)) { seen.add(f.name); into.push(f); }
  return into;
}

/** Ids of every source step that feeds `id` (directly or through other steps). */
export function upstreamSourceIds(g: FlowGraph, id: string): string[] {
  const out = new Set<string>(), seen = new Set<string>();
  const walk = (n: string) => {
    if (seen.has(n)) return;
    seen.add(n);
    const node = g.nodes.find((x) => x.id === n);
    if (node?.type === "source") out.add(n);
    for (const e of g.edges) if (e.target === n) walk(e.source);
  };
  for (const e of g.edges) if (e.target === id) walk(e.source);
  return [...out];
}

function describe(id: string, port?: string): string {
  return port ? `the ${port} input of '${id}'` : `'${id}'`;
}

/** The fields arriving at a step: from the edge on `port` (join: left / right, lookup: main / ref), or from its only input. */
export function inputFields(g: FlowGraph, id: string, port: string | undefined, sources: SourceFields, depth = 0): Fields {
  const ins = g.edges.filter((e) => e.target === id);
  const e = port ? ins.find((x) => (x.targetPort ?? "main") === port) : ins.length === 1 ? ins[0] : undefined;
  if (!e) return no(port ? `nothing is connected to ${describe(id, port)} yet` : ins.length ? `${id} has several inputs` : `nothing is connected to ${id} yet`);
  return fieldsOut(g, e.source, sources, depth + 1);
}

/** The fields of ALL inputs of a step together, without repeats (what a Union has to choose its output columns from). */
export function allInputFields(g: FlowGraph, id: string, sources: SourceFields, depth = 0): Fields {
  const ins = g.edges.filter((e) => e.target === id);
  if (!ins.length) return no(`nothing is connected to ${id} yet`);
  const out: FieldInfo[] = [];
  for (const e of ins) {
    const f = fieldsOut(g, e.source, sources, depth + 1);
    if (!f.ok) return f;
    addNew(out, f.fields);
  }
  return ok(out);
}

/** The fields a step passes on. */
export function fieldsOut(g: FlowGraph, id: string, sources: SourceFields, depth = 0): Fields {
  if (depth > MAX_DEPTH) return no("the flow is too deeply nested (or loops) to follow");
  const n = g.nodes.find((x) => x.id === id);
  if (!n) return no(`step '${id}' not found`);
  const c = n.config;
  const input = (port?: string) => inputFields(g, id, port, sources, depth);
  switch (n.type) {
    case "source": return sources[id] ?? no(`the fields of source '${id}' are not known yet: choose its connection and file/table`);
    case "filter": case "dedupe": case "validate": case "route": return input();
    case "map": {
      const targets = ((c.mappings as { target?: string }[] | undefined) ?? []).map((m) => String(m.target ?? "").trim()).filter(Boolean);
      if (!c.keep_unmapped) return targets.length ? ok(targets.map((name) => ({ name }))) : no(`'${id}' has no mappings yet`);
      const inp = input();  // unmapped fields are kept: they are the input's fields, then the mapped targets (which replace a field of the same name)
      return inp.ok ? ok(addNew([...inp.fields], targets.map((name) => ({ name })))) : inp;
    }
    case "lookup": {
      const main = input("main");
      if (!main.ok) return main;
      const brought = ((c.fields as { ref?: string; as?: string }[] | undefined) ?? []).map((f) => String(f.as || f.ref || "").trim()).filter(Boolean);
      return ok(addNew([...main.fields], brought.map((name) => ({ name }))));
    }
    case "join": {
      const l = input("left"), r = input("right");
      if (!l.ok) return l;
      if (!r.ok) return r;
      const prefix = typeof c.right_prefix === "string" ? c.right_prefix : "right_";  // a right field whose name the left already has is renamed with the prefix
      const left = new Set(l.fields.map((f) => f.name));
      return ok(addNew([...l.fields], r.fields.map((f) => ({ ...f, name: left.has(f.name) ? prefix + f.name : f.name }))));
    }
    case "union": {
      const all = allInputFields(g, id, sources, depth);
      return all.ok ? ok(addNew(names(c.columns).map((name) => ({ name })), all.fields)) : all;  // the columns listed first, then whatever the inputs add
    }
    case "aggregate": {
      const aggs = ((c.aggregations as { target?: string }[] | undefined) ?? []).map((a) => String(a.target ?? "").trim()).filter(Boolean);
      const out = addNew(names(c.group_by).map((name) => ({ name })), aggs.map((name) => ({ name })));
      return out.length ? ok(out) : no(`'${id}' has no group by or aggregations yet`);
    }
    case "target": return no("a target has no output");
  }
}

// Mapping sheet model. An integration is a list of BLOCKS; each block reads one source and writes one target:
//   source -> [filter] -> [reference lookups] -> field mapping -> [checks] -> target
// Every target field has one OPERATION (copy, join text, substring, value map, ...). compile() turns the sheet into the SAME backend
// definition the canvas designer produces, so publish / deploy / run are unchanged. The sheet is kept in definition.ui.simple (version 2).
import type { BackendEdge, BackendNode, FlowDefinition } from "./flowModel";

// ------------------------------------------------------------------------------------------------ operations
export type Op =
  | "copy" | "fixed" | "join" | "append" | "prepend" | "substr" | "left" | "right" | "upper" | "lower" | "proper" | "trim"
  | "replace" | "pad" | "valuemap" | "lookup" | "formula";
export interface Slot { k: "col" | "text" | "num"; label: string }
export interface OpDef { label: string; group: string; slots: Slot[]; hint?: string }

const C: Slot = { k: "col", label: "column" };
export const OPS: Record<Op, OpDef> = {
  copy: { label: "Copy", group: "Basic", slots: [C] },
  fixed: { label: "Fixed value", group: "Basic", slots: [{ k: "text", label: "value" }] },
  join: { label: "Join text (concatenate)", group: "Text", slots: [], hint: "Add columns and text in the order they should appear." },
  append: { label: "Append text", group: "Text", slots: [C, { k: "text", label: "text to add at the end" }] },
  prepend: { label: "Prepend text", group: "Text", slots: [{ k: "text", label: "text to add at the start" }, C] },
  substr: { label: "Substring", group: "Text", slots: [C, { k: "num", label: "start (1 = first)" }, { k: "num", label: "length (blank = to end)" }] },
  left: { label: "Left characters", group: "Text", slots: [C, { k: "num", label: "how many" }] },
  right: { label: "Right characters", group: "Text", slots: [C, { k: "num", label: "how many" }] },
  upper: { label: "UPPERCASE", group: "Text", slots: [C] },
  lower: { label: "lowercase", group: "Text", slots: [C] },
  proper: { label: "Proper Case", group: "Text", slots: [C] },
  trim: { label: "Trim spaces", group: "Text", slots: [C] },
  replace: { label: "Replace text", group: "Text", slots: [C, { k: "text", label: "find" }, { k: "text", label: "replace with" }] },
  pad: { label: "Pad left (e.g. leading zeros)", group: "Text", slots: [C, { k: "num", label: "total width" }, { k: "text", label: "pad with (1 char)" }] },
  valuemap: { label: "Value map (static lookup)", group: "Lookup", slots: [C], hint: "Type the values to translate. Anything not listed gets the default." },
  lookup: { label: "Look up in another file", group: "Lookup", slots: [C] },
  formula: { label: "Formula", group: "Advanced", slots: [] },
};
export const OP_GROUPS = ["Basic", "Text", "Lookup", "Advanced"];

/** Functions the formula box understands (shown as a one-click insert list). */
export const FORMULA_FUNCTIONS: { name: string; insert: string; help: string }[] = [
  { name: "concat", insert: "concat(a, b)", help: "join text" }, { name: "substr", insert: "substr(x, 0, 3)", help: "part of text (0 = first)" },
  { name: "left", insert: "left(x, 3)", help: "first N characters" }, { name: "right", insert: "right(x, 3)", help: "last N characters" },
  { name: "upper", insert: "upper(x)", help: "UPPERCASE" }, { name: "lower", insert: "lower(x)", help: "lowercase" },
  { name: "proper", insert: "proper(x)", help: "Proper Case" }, { name: "trim", insert: "trim(x)", help: "remove spaces" },
  { name: "replace", insert: "replace(x, 'old', 'new')", help: "replace text" }, { name: "split", insert: "split(x, '-', 0)", help: "piece of text" },
  { name: "lpad", insert: "lpad(x, 5, '0')", help: "pad on the left" }, { name: "rpad", insert: "rpad(x, 5, ' ')", help: "pad on the right" },
  { name: "len", insert: "len(x)", help: "length" }, { name: "coalesce", insert: "coalesce(x, 'n/a')", help: "first non-empty" },
  { name: "int", insert: "int(x)", help: "to whole number" }, { name: "float", insert: "float(x)", help: "to decimal" },
  { name: "round", insert: "round(x, 2)", help: "round" }, { name: "abs", insert: "abs(x)", help: "absolute value" },
  { name: "contains", insert: "contains(x, 'abc')", help: "true if text contains" }, { name: "startswith", insert: "startswith(x, 'ab')", help: "true if starts with" },
  { name: "endswith", insert: "endswith(x, 'ab')", help: "true if ends with" }, { name: "is_null", insert: "is_null(x)", help: "true if empty" },
  { name: "to_date", insert: "to_date(x)", help: "text to date" }, { name: "format_date", insert: "format_date(to_date(x), '%d/%m/%Y')", help: "date to text" },
  { name: "today", insert: "today()", help: "today's date" }, { name: "map_value", insert: "map_value(x, [['A','Alpha'],['B','Beta']], 'other')", help: "static lookup" },
  { name: "if", insert: "'yes' if x == 1 else 'no'", help: "IF … THEN … ELSE" },
];

export interface LookupSpec { connection: string; object: string; matchColumn: string; returnField: string }
export interface Part { id: string; kind: "col" | "text"; value: string }
export interface VMap { rows: { id: string; from: string; to: string }[]; mode: "blank" | "keep" | "text"; text: string }
export interface MapRowS { id: string; target: string; op: Op; a: string[]; parts: Part[]; vmap: VMap; lookup: LookupSpec; formula: string }

export type RuleKind = "required" | "regex" | "allowed" | "maxlen" | "type" | "expr";
export type RuleAction = "reject" | "warn" | "stop";
export interface RuleS { id: string; field: string; kind: RuleKind; param: string; action: RuleAction }

export interface BlockS {
  id: string; name: string;
  source: { connection: string; object: string };
  target: { connection: string; object: string; key: string };
  filter: string;
  rows: MapRowS[];
  rules: RuleS[];
}
export interface SimpleModel { version: 2; blocks: BlockS[] }

let seq = 0;
export const uid = () => `${Date.now().toString(36)}${(seq++).toString(36)}`;
export const emptyLookup = (): LookupSpec => ({ connection: "", object: "", matchColumn: "", returnField: "" });
export const newPart = (kind: Part["kind"] = "col"): Part => ({ id: uid(), kind, value: "" });
export const newVRow = () => ({ id: uid(), from: "", to: "" });
export const newRow = (op: Op = "copy"): MapRowS => ({
  id: uid(), target: "", op, a: ["", "", ""], parts: [newPart("col"), newPart("text")], vmap: { rows: [newVRow()], mode: "blank", text: "" }, lookup: emptyLookup(), formula: "" });
export const newRule = (): RuleS => ({ id: uid(), field: "", kind: "required", param: "", action: "reject" });
export const newBlock = (n: number): BlockS => ({
  id: uid(), name: n === 1 ? "Mapping" : `Mapping ${n}`, source: { connection: "", object: "" }, target: { connection: "", object: "", key: "" },
  filter: "", rows: [newRow()], rules: [],
});
export const emptyModel = (): SimpleModel => ({ version: 2, blocks: [newBlock(1)] });
export const splitList = (s: string) => s.split(",").map((x) => x.trim()).filter(Boolean);

// ------------------------------------------------------------------------------------------------ expression building
const RESERVED = new Set(["and", "or", "not", "if", "else", "in", "is", "None", "True", "False", "lambda", "for", "while", "from", "import"]);
const q = (s: string) => JSON.stringify(s);
export const isPlainName = (c: string) => /^[A-Za-z_][A-Za-z0-9_]*$/.test(c) && !RESERVED.has(c);
/** How a column is written inside an expression: plain names as-is, anything else (spaces, punctuation) via col("..."). */
export const ref = (c: string) => (isPlainName(c.trim()) ? c.trim() : `col(${q(c.trim())})`);
const intOf = (s: string) => Math.trunc(Number(s));
const isInt = (s: string) => /^\d+$/.test(s.trim());

type Built = { kind: "source"; source: string } | { kind: "const"; value: string } | { kind: "expr"; expr: string } | { kind: "lookup" };

export function build(r: MapRowS): Built {
  const [a0, a1, a2] = r.a.map((x) => x ?? "");
  switch (r.op) {
    case "copy": return { kind: "source", source: a0.trim() };
    case "fixed": return { kind: "const", value: a0 };
    case "join": return { kind: "expr", expr: `concat(${r.parts.filter((p) => p.value !== "").map((p) => (p.kind === "col" ? ref(p.value) : q(p.value))).join(", ")})` };
    case "append": return { kind: "expr", expr: `concat(${ref(a0)}, ${q(a1)})` };
    case "prepend": return { kind: "expr", expr: `concat(${q(a0)}, ${ref(a1)})` };
    case "substr": return { kind: "expr", expr: `substr(${ref(a0)}, ${Math.max(intOf(a1 || "1") - 1, 0)}${a2.trim() ? `, ${intOf(a2)}` : ""})` };
    case "left": return { kind: "expr", expr: `left(${ref(a0)}, ${intOf(a1)})` };
    case "right": return { kind: "expr", expr: `right(${ref(a0)}, ${intOf(a1)})` };
    case "upper": case "lower": case "proper": case "trim": return { kind: "expr", expr: `${r.op}(${ref(a0)})` };
    case "replace": return { kind: "expr", expr: `replace(${ref(a0)}, ${q(a1)}, ${q(a2)})` };
    case "pad": return { kind: "expr", expr: `lpad(${ref(a0)}, ${intOf(a1)}, ${q(a2 || " ")})` };
    case "valuemap": {
      const pairs = r.vmap.rows.filter((x) => x.from !== "").map((x) => `[${q(x.from)}, ${q(x.to)}]`).join(", ");
      const dflt = r.vmap.mode === "keep" ? ref(a0) : r.vmap.mode === "text" ? q(r.vmap.text) : "None";
      return { kind: "expr", expr: `map_value(${ref(a0)}, [${pairs}], ${dflt})` };
    }
    case "lookup": return { kind: "lookup" };
    case "formula": return { kind: "expr", expr: r.formula.trim() };
  }
}

/** The expression/column a row will use, for the "what will this do" preview line (plain text, never executed). */
export function describe(r: MapRowS): string {
  const b = build(r);
  return b.kind === "source" ? b.source : b.kind === "const" ? JSON.stringify(b.value) : b.kind === "expr" ? b.expr : `lookup ${r.lookup.object}`;
}

// ------------------------------------------------------------------------------------------------ checks
const active = (r: MapRowS) => r.target.trim() !== "";

export function checkModel(m: SimpleModel): string[] {
  const out: string[] = [];
  m.blocks.forEach((b) => {
    const w = (msg: string) => out.push(`${b.name}: ${msg}`);
    if (!b.source.connection || !b.source.object.trim()) w("choose the source connection and file/table");
    if (!b.target.connection || !b.target.object.trim()) w("choose the target connection and file/table");
    const rows = b.rows.filter(active);
    if (rows.length === 0) w("add at least one field to the mapping");
    const seen = new Set<string>();
    for (const r of rows) {
      const t = r.target.trim();
      if (seen.has(t)) w(`target field '${t}' appears more than once`);
      seen.add(t);
      const need = (ok: boolean, what: string) => { if (!ok) w(`'${t}': ${what}`); };
      const [a0, a1, a2] = r.a;
      switch (r.op) {
        case "copy": case "upper": case "lower": case "proper": case "trim": need(!!a0?.trim(), "choose the column"); break;
        case "fixed": break;
        case "join": need(r.parts.some((p) => p.value !== ""), "add at least one column or text to join"); break;
        case "append": need(!!a0?.trim(), "choose the column"); need(!!a1, "enter the text to append"); break;
        case "prepend": need(!!a1?.trim(), "choose the column"); need(!!a0, "enter the text to prepend"); break;
        case "substr": need(!!a0?.trim(), "choose the column"); need(!a1?.trim() || (isInt(a1) && intOf(a1) >= 1), "start must be a whole number, 1 or more");
          need(!a2?.trim() || isInt(a2), "length must be a whole number"); break;
        case "left": case "right": need(!!a0?.trim(), "choose the column"); need(isInt(a1 ?? ""), "enter how many characters (a whole number)"); break;
        case "replace": need(!!a0?.trim(), "choose the column"); need(!!a1, "enter the text to find"); break;
        case "pad": need(!!a0?.trim(), "choose the column"); need(isInt(a1 ?? ""), "enter the total width (a whole number)"); break;
        case "valuemap": need(!!a0?.trim(), "choose the column"); need(r.vmap.rows.some((x) => x.from !== ""), "add at least one value to translate"); break;
        case "lookup": {
          const l = r.lookup;
          need(!!a0?.trim(), "choose the column to look up");
          need(!!l.connection && !!l.object.trim() && !!l.matchColumn.trim() && !!l.returnField.trim(), "fill in the other file, the column to match and the column to return");
          break;
        }
        case "formula": need(!!r.formula.trim(), "enter the formula"); break;
      }
    }
    for (const r of b.rules) {
      if (r.kind !== "required" && r.kind !== "expr" && !r.param.trim()) w(`check on '${r.field || "?"}': a ${r.kind} check needs a value`);
      if (r.kind !== "expr" && !r.field.trim()) w("every check except 'custom' needs a field");
    }
  });
  return out;
}

// ------------------------------------------------------------------------------------------------ compile
export const ids = (i: number) => ({
  src: `b${i + 1}_src`, flt: `b${i + 1}_filter`, map: `b${i + 1}_map`, val: `b${i + 1}_validate`, tgt: `b${i + 1}_target`,
  ref: (k: number) => `b${i + 1}_ref${k + 1}`, lk: (k: number) => `b${i + 1}_lookup${k + 1}`,
});

function ruleConfig(r: RuleS): Record<string, unknown> {
  const out: Record<string, unknown> = { kind: r.kind, severity: r.action === "warn" ? "warning" : "error", action: r.action };
  if (r.field.trim()) out.field = r.field.trim();
  const p = r.param;
  if (r.kind === "regex") out.pattern = p;
  else if (r.kind === "allowed") out.values = splitList(p);
  else if (r.kind === "maxlen") out.max = Number(p) || 0;
  else if (r.kind === "type") out.type = p.trim();
  else if (r.kind === "expr") out.expr = p;
  return out;
}

export function compile(m: SimpleModel): FlowDefinition {
  const nodes: BackendNode[] = [];
  const edges: BackendEdge[] = [];
  const positions: Record<string, { x: number; y: number }> = {};
  const X = 270;
  m.blocks.forEach((b, bi) => {
    const id = ids(bi);
    const y0 = bi * 260;
    let col = 0;
    const place = (nid: string, row = 0) => { positions[nid] = { x: 40 + col * X, y: y0 + row * 130 }; };
    const rows = b.rows.filter(active);

    nodes.push({ id: id.src, type: "source", config: { connection: b.source.connection, object: b.source.object.trim() } });
    place(id.src);
    let prev = id.src;
    const link = (to: string) => { edges.push({ source: prev, target: to }); prev = to; };

    if (b.filter.trim()) { col++; nodes.push({ id: id.flt, type: "filter", config: { condition: b.filter.trim() } }); place(id.flt); link(id.flt); }
    const alias = new Map<string, string>();
    rows.filter((r) => r.op === "lookup").forEach((r, k) => {
      col++;
      const a = `${r.target.trim()}__lk`;
      alias.set(r.id, a);
      nodes.push({ id: id.ref(k), type: "source", config: { connection: r.lookup.connection, object: r.lookup.object.trim() } });
      nodes.push({ id: id.lk(k), type: "lookup", config: {
        keys: [r.a[0].trim()], ref_keys: [r.lookup.matchColumn.trim()], fields: [{ ref: r.lookup.returnField.trim(), as: a }], on_miss: "null" } });
      positions[id.ref(k)] = { x: 40 + col * X, y: y0 + 130 }; place(id.lk(k));
      edges.push({ source: prev, target: id.lk(k), target_port: "main" });
      edges.push({ source: id.ref(k), target: id.lk(k), target_port: "ref" });
      prev = id.lk(k);
    });

    col++;
    nodes.push({ id: id.map, type: "map", config: { keep_unmapped: false, mappings: rows.map((r) => {
      const target = r.target.trim(), x = build(r);
      if (x.kind === "expr") return { target, expr: x.expr };
      if (x.kind === "const") return { target, const: x.value };
      if (x.kind === "lookup") return { target, source: alias.get(r.id)! };
      return { target, source: x.source };
    }) } });
    place(id.map); link(id.map);

    if (b.rules.length) { col++; nodes.push({ id: id.val, type: "validate", config: { rules: b.rules.map(ruleConfig) } }); place(id.val); link(id.val); }
    col++;
    nodes.push({ id: id.tgt, type: "target", config: { connection: b.target.connection, object: b.target.object.trim(), key: splitList(b.target.key) } });
    place(id.tgt); link(id.tgt);
  });
  return { chunk_size: 1000, nodes, edges, ui: { positions, simple: m } };
}

// ------------------------------------------------------------------------------------------------ load (and upgrade older saves)
interface V1Row { id: string; type: "asis" | "lookup" | "formula" | "default"; source: string; target: string; formula: string; defaultValue: string; lookup: LookupSpec }

export function parseSimple(def: FlowDefinition | undefined): SimpleModel | null {
  const s = def?.ui?.simple as { version?: number; blocks?: unknown[] } | undefined;
  if (!s || !Array.isArray(s.blocks) || !s.blocks.length) return null;
  if (s.version === 2) return s as SimpleModel;
  if (s.version === 1) { // first-generation sheet: copy / lookup / formula / default
    const blocks = (s.blocks as (Omit<BlockS, "rows"> & { rows: V1Row[] })[]).map((b) => ({
      ...b, rows: b.rows.map((r): MapRowS => {
        const n = newRow(r.type === "asis" ? "copy" : r.type === "default" ? "fixed" : r.type);
        n.id = r.id; n.target = r.target; n.lookup = r.lookup ?? emptyLookup(); n.formula = r.formula ?? "";
        n.a = [r.type === "default" ? r.defaultValue ?? "" : r.source ?? "", "", ""];
        return n;
      }),
    }));
    return { version: 2, blocks };
  }
  return null;
}

/** Map a server message ("b1_map: unknown field 'x'") back to the block name and a friendly step name. */
export function friendlyProblem(m: SimpleModel, msg: string): string {
  const mt = /^b(\d+)_(src|filter|ref\d+|lookup\d+|map|validate|target)\b[:\s-]*/.exec(msg);
  if (!mt) return msg;
  const b = m.blocks[Number(mt[1]) - 1];
  const step = { src: "Source", filter: "Filter", map: "Mapping", validate: "Checks", target: "Target" }[mt[2]]
    ?? (mt[2].startsWith("ref") ? "Lookup file" : "Lookup");
  return `${b ? b.name : `Mapping ${mt[1]}`} › ${step}: ${msg.slice(mt[0].length)}`;
}

// ------------------------------------------------------------------------------------------------ import from a canvas definition
export interface ImportResult {
  model: SimpleModel;
  notes: string[];
  /** Targets whose chain uses steps the sheet cannot express (join, aggregate, dedupe, union, route...). Not in `model`. */
  skipped: { target: string; reason: string }[];
}
export type ColumnsOf = (connection: string, object: string) => Promise<string[]>;

const SIMPLE_TYPES = new Set(["source", "filter", "lookup", "map", "validate", "target"]);
const str = (v: unknown) => (typeof v === "string" ? v : v == null ? "" : String(v));
const list = (v: unknown): string[] => (Array.isArray(v) ? v.map(str) : []);
const copyRow = (target: string, source: string) => { const r = newRow("copy"); r.target = target; r.a[0] = source; return r; };

/** Recognise the simplest expression shapes so they come back as a friendly operation instead of a raw formula. */
function rowFromExpr(target: string, expr: string): MapRowS {
  const t = expr.trim();
  const one = /^(upper|lower|proper|trim)\(\s*([A-Za-z_]\w*)\s*\)$/.exec(t);
  const r = newRow("formula"); r.target = target; r.formula = t;
  if (one) { r.op = one[1] as Op; r.a[0] = one[2]; }
  return r;
}

export async function importCanvas(def: FlowDefinition, columnsOf?: ColumnsOf): Promise<ImportResult> {
  const nodes = new Map(def.nodes.map((n) => [n.id, n]));
  const inputs = (id: string) => def.edges.filter((e) => e.target === id);
  const out: ImportResult = { model: { version: 2, blocks: [] }, notes: [], skipped: [] };

  for (const tgt of def.nodes.filter((n) => n.type === "target")) {
    const chain: BackendNode[] = [];
    const refs = new Map<string, BackendNode>();
    let cur: BackendNode | undefined = tgt;
    let bad = "";
    for (let guard = 0; cur && guard < 200; guard++) {
      if (!SIMPLE_TYPES.has(cur.type)) { bad = `uses a "${cur.type}" step (${cur.id})`; break; }
      chain.unshift(cur);
      if (cur.type === "source") break;
      const ins = inputs(cur.id);
      let main = ins;
      if (cur.type === "lookup") {
        main = ins.filter((e) => (e.target_port ?? "main") === "main");
        const ref = ins.find((e) => e.target_port === "ref");
        const refNode = ref ? nodes.get(ref.source) : undefined;
        if (!refNode || refNode.type !== "source") { bad = `has a lookup (${cur.id}) whose reference is not a plain source`; break; }
        refs.set(cur.id, refNode);
      }
      if (main.length !== 1) { bad = `has a step (${cur.id}) with ${main.length} inputs`; break; }
      cur = nodes.get(main[0].source);
    }
    if (!bad && chain[0]?.type !== "source") bad = "does not start from a source";
    if (!bad && chain.filter((n) => n.type === "map").length > 1) bad = "has more than one mapping step";
    if (!bad && chain.some((n) => n.type === "lookup" && (list(n.config.keys).length !== 1 || list(n.config.ref_keys).length !== 1))) bad = "has a lookup that matches on several columns";
    if (bad) { out.skipped.push({ target: tgt.id, reason: bad }); continue; }

    const src = chain[0], mapNode = chain.find((n) => n.type === "map");
    const b: BlockS = {
      id: uid(), name: str(tgt.config.object) || tgt.id,
      source: { connection: str(src.config.connection), object: str(src.config.object) },
      target: { connection: str(tgt.config.connection), object: str(tgt.config.object), key: list(tgt.config.key).join(", ") },
      filter: "", rows: [], rules: [],
    };
    const conds: string[] = [];
    if (str(src.config.where).trim()) conds.push(str(src.config.where).trim());
    for (const n of chain) if (n.type === "filter" && str(n.config.condition).trim()) conds.push(str(n.config.condition).trim());
    b.filter = conds.length > 1 ? conds.map((c) => `(${c})`).join(" and ") : conds[0] ?? "";
    for (const n of [src, tgt]) if (n.config.options && Object.keys(n.config.options as object).length) out.notes.push(`${b.name}: connector options on ${n.id} are not kept`);
    if (list(tgt.config.columns).length) out.notes.push(`${b.name}: the fixed output column order is not kept`);

    const aliasRow = new Map<string, MapRowS>();
    for (const n of chain.filter((x) => x.type === "lookup")) {
      const ref = refs.get(n.id)!;
      for (const f of (Array.isArray(n.config.fields) ? n.config.fields : []) as { ref?: string; as?: string }[]) {
        const r = newRow("lookup");
        r.a[0] = list(n.config.keys)[0];
        r.target = str(f.as) || str(f.ref);
        r.lookup = { connection: str(ref.config.connection), object: str(ref.config.object), matchColumn: list(n.config.ref_keys)[0], returnField: str(f.ref) };
        aliasRow.set(r.target, r);
      }
      if (str(n.config.on_miss) === "reject") out.notes.push(`${b.name}: lookup ${n.id} rejected records with no match; the sheet leaves the value empty instead`);
    }

    let rows: MapRowS[] = [];
    if (mapNode) {
      for (const m of (Array.isArray(mapNode.config.mappings) ? mapNode.config.mappings : []) as Record<string, unknown>[]) {
        const target = str(m.target);
        if (!target) continue;
        if ("expr" in m) rows.push(rowFromExpr(target, str(m.expr)));
        else if ("const" in m && !("source" in m)) { const r = newRow("fixed"); r.target = target; r.a[0] = str(m.const); rows.push(r); }
        else {
          const lk = aliasRow.get(str(m.source));
          if (lk) rows.push({ ...lk, id: uid(), target });
          else rows.push(copyRow(target, str(m.source)));
        }
      }
      if (mapNode.config.keep_unmapped) {
        const have = new Set(rows.map((r) => r.target));
        for (const c of await safeCols(columnsOf, b.source, out.notes, b.name)) if (!have.has(c)) rows.push(copyRow(c, c));
      }
    } else {
      const cols = await safeCols(columnsOf, b.source, out.notes, b.name);
      rows = cols.map((c) => copyRow(c, c));
      for (const lk of aliasRow.values()) rows.push({ ...lk, id: uid() });
      if (!cols.length) out.notes.push(`${b.name}: it had no mapping step (every source column passed through) and the column list could not be read, so add the fields you need`);
    }
    b.rows = rows.length ? rows : [newRow()];

    const mapIdx = mapNode ? chain.indexOf(mapNode) : -1;
    for (const n of chain.filter((x) => x.type === "validate")) {
      const before = mapIdx >= 0 && chain.indexOf(n) < mapIdx;
      for (const rc of (Array.isArray(n.config.rules) ? n.config.rules : []) as Record<string, unknown>[]) {
        const kind = (["required", "regex", "allowed", "maxlen", "type", "expr"].includes(str(rc.kind)) ? str(rc.kind) : "required") as RuleKind;
        const r = newRule(); r.kind = kind; r.field = str(rc.field);
        r.action = str(rc.action) === "stop" ? "stop" : str(rc.action) === "warn" || str(rc.severity) !== "error" ? "warn" : "reject";
        r.param = kind === "regex" ? str(rc.pattern) : kind === "allowed" ? list(rc.values).join(", ") : kind === "maxlen" ? str(rc.max)
          : kind === "type" ? str(rc.type) : kind === "expr" ? str(rc.expr) : "";
        if (before) { // the sheet checks MAPPED fields; a canvas rule written against source fields is re-pointed
          if (kind === "expr") { out.notes.push(`${b.name}: a custom check on source fields (${r.param}) was left out; re-create it on a target field`); continue; }
          const hit = b.rows.find((x) => x.op === "copy" && x.a[0] === r.field);
          if (!hit) { out.notes.push(`${b.name}: the ${kind} check on '${r.field}' was left out because '${r.field}' is not copied to the target`); continue; }
          if (hit.target !== r.field) out.notes.push(`${b.name}: the check on source field '${r.field}' now checks target field '${hit.target}'`);
          r.field = hit.target;
        }
        b.rules.push(r);
      }
    }
    out.model.blocks.push(b);
  }
  if (!out.model.blocks.length) out.model.blocks.push(newBlock(1));
  return out;
}

async function safeCols(fn: ColumnsOf | undefined, s: { connection: string; object: string }, notes: string[], name: string): Promise<string[]> {
  if (!fn || !s.connection || !s.object) return [];
  try { return await fn(s.connection, s.object); }
  catch (e) { notes.push(`${name}: could not read the source columns (${(e as Error).message})`); return []; }
}

// Graph model shared by the designer. The backend is the source of truth for validation; this module only
// converts between React Flow state and the backend flow definition, and describes node forms.

export type NodeType =
  | "source" | "map" | "filter" | "join" | "lookup" | "union"
  | "aggregate" | "dedupe" | "validate" | "route" | "target";

export type Category = "source" | "transform" | "combine" | "validate" | "route" | "target";

export interface BackendNode { id: string; type: NodeType; config: Record<string, unknown> }
export interface BackendEdge { source: string; target: string; source_port?: string | null; target_port?: string | null }
export interface FlowDefinition {
  nodes: BackendNode[];
  edges: BackendEdge[];
  chunk_size?: number;
  fail_fast?: boolean;
  ui?: { positions: Record<string, { x: number; y: number }>; simple?: unknown };
}

export const CATEGORY: Record<NodeType, Category> = {
  source: "source", map: "transform", filter: "transform", dedupe: "transform", aggregate: "transform",
  join: "combine", lookup: "combine", union: "combine", validate: "validate", route: "route", target: "target",
};

export const LABEL: Record<NodeType, string> = {
  source: "Source", map: "Field mapping", filter: "Filter", join: "Join", lookup: "Lookup", union: "Union / append",
  aggregate: "Aggregate", dedupe: "Deduplicate", validate: "Validation", route: "Conditional route", target: "Target",
};

export const PALETTE_GROUPS: { title: string; types: NodeType[] }[] = [
  { title: "Sources", types: ["source"] },
  { title: "Transformations", types: ["map", "filter", "dedupe", "aggregate"] },
  { title: "Combine", types: ["join", "lookup", "union"] },
  { title: "Validation & routing", types: ["validate", "route"] },
  { title: "Targets", types: ["target"] },
];

/** Input handle ids for a node type. `undefined` means one anonymous input. */
export function inputPorts(type: NodeType): string[] | undefined {
  if (type === "join") return ["left", "right"];
  if (type === "lookup") return ["main", "ref"];
  return undefined;
}

/** Output handle ids. Route nodes expose one per route plus "default". `undefined` = one anonymous output. */
export function outputPorts(type: NodeType, config: Record<string, unknown>): string[] | undefined {
  if (type !== "route") return undefined;
  const routes = (config.routes as { name?: string }[] | undefined) ?? [];
  return [...routes.map((r) => r.name ?? "").filter(Boolean), "default"];
}

export const hasInput = (t: NodeType) => t !== "source";
export const hasOutput = (t: NodeType) => t !== "target";

export const DEFAULT_CONFIG: Record<NodeType, Record<string, unknown>> = {
  source: { connection: "", object: "" },
  target: { connection: "", object: "", write_mode: "overwrite" },
  map: { mappings: [], keep_unmapped: false },
  filter: { condition: "" },
  join: { type: "inner", left_keys: [], right_keys: [], right_prefix: "right_" },
  lookup: { keys: [], ref_keys: [], fields: [], on_miss: "null" },
  union: {},
  aggregate: { group_by: [], aggregations: [] },
  dedupe: { keys: [] },
  validate: { rules: [] },
  route: { mode: "first", routes: [] },
};

export function newNodeId(type: NodeType, existing: string[]): string {
  let i = 1;
  while (existing.includes(`${type}_${i}`)) i++;
  return `${type}_${i}`;
}

/** Would adding source->target create a cycle? (The backend also rejects cycles at validation.) */
export function wouldCycle(edges: { source: string; target: string }[], source: string, target: string): boolean {
  if (source === target) return true;
  const adj = new Map<string, string[]>();
  for (const e of edges) adj.set(e.source, [...(adj.get(e.source) ?? []), e.target]);
  const stack = [target];
  const seen = new Set<string>();
  while (stack.length) {
    const n = stack.pop()!;
    if (n === source) return true;
    if (seen.has(n)) continue;
    seen.add(n);
    stack.push(...(adj.get(n) ?? []));
  }
  return false;
}

// ---------------------------------------------------------------- designer <-> definition
export interface DesignerNode { id: string; type: NodeType; position: { x: number; y: number }; config: Record<string, unknown> }
export interface DesignerEdge { id: string; source: string; target: string; sourceHandle?: string | null; targetHandle?: string | null }

export function toDefinition(
  nodes: DesignerNode[], edges: DesignerEdge[], extra: Pick<FlowDefinition, "chunk_size" | "fail_fast"> = {},
): FlowDefinition {
  return {
    ...extra,
    nodes: nodes.map((n) => ({ id: n.id, type: n.type, config: n.config })),
    edges: edges.map((e) => {
      const src = nodes.find((n) => n.id === e.source);
      const out: BackendEdge = { source: e.source, target: e.target };
      if (src?.type === "route" && e.sourceHandle) out.source_port = e.sourceHandle;
      if (e.targetHandle) out.target_port = e.targetHandle;
      return out;
    }),
    ui: { positions: Object.fromEntries(nodes.map((n) => [n.id, n.position])) },
  };
}

export function fromDefinition(def: FlowDefinition): { nodes: DesignerNode[]; edges: DesignerEdge[] } {
  const pos = def.ui?.positions ?? {};
  const nodes = def.nodes.map((n, i) => ({
    id: n.id, type: n.type, config: n.config ?? {},
    position: pos[n.id] ?? { x: 80 + (i % 4) * 260, y: 60 + Math.floor(i / 4) * 160 },
  }));
  const edges = def.edges.map((e, i) => ({
    id: `e${i}_${e.source}_${e.target}`, source: e.source, target: e.target,
    sourceHandle: e.source_port ?? null, targetHandle: e.target_port ?? null,
  }));
  return { nodes, edges };
}

// ---------------------------------------------------------------- form specs
/** Where a drop-down gets its choices: the fields arriving at the step ("input"), the columns of the target it writes to ("target"). `when`: only for rows whose `key` equals `equals`. */
export type ColPick = { from: "input" | "target"; when?: { key: string; equals: string } };
export type Col = { key: string; label: string; kind: "text" | "select"; options?: string[]; wide?: boolean; pick?: ColPick };
export type Field =
  | { kind: "text"; key: string; label: string; placeholder?: string; help?: string }
  | { kind: "select"; key: string; label: string; options: string[] }
  | { kind: "bool"; key: string; label: string }
  /** `pick`: offer field names in a drop-down. "" = the step's only input, "*" = every input together, else the input port (join: left / right). */
  | { kind: "list"; key: string; label: string; help?: string; pick?: string }
  | { kind: "connection"; key: string; label: string }
  | { kind: "json"; key: string; label: string; help?: string }
  | { kind: "rows"; key: string; label: string; cols: Col[]; help?: string };

const MAP_KINDS = ["source", "expr", "const"];
const RULE_KINDS = ["required", "regex", "allowed", "maxlen", "type", "expr", "exists", "not_exists"];

export const FORMS: Record<NodeType, Field[]> = {
  source: [
    { kind: "connection", key: "connection", label: "Connection" },
    { kind: "text", key: "object", label: "File / table", placeholder: "employees.csv" },
    { kind: "text", key: "where", label: "Source filter (optional)", placeholder: "country == 'US'",
      help: "Expression evaluated per record." },
    { kind: "json", key: "options", label: "Connector options (optional)", help: "Pagination, record path, file format… depends on the connection type." },
  ],
  target: [
    { kind: "connection", key: "connection", label: "Connection" },
    { kind: "text", key: "object", label: "File / table", placeholder: "out.csv" },
    { kind: "list", key: "columns", label: "Output columns (optional)", help: "Defines the column order.", pick: "" },
    { kind: "list", key: "key", label: "Record key fields", help: "Used to identify records in error reports.", pick: "" },
    { kind: "json", key: "options", label: "Connector options (optional)", help: "Write method, idempotency header, atomic file publish… depends on the connection type." },
  ],
  map: [
    { kind: "rows", key: "mappings", label: "Field mappings", help: "source = copy a field, expr = formula, const = fixed value.",
      cols: [{ key: "target", label: "Target field", kind: "text", pick: { from: "target" } }, { key: "kind", label: "Type", kind: "select", options: MAP_KINDS },
        { key: "value", label: "Value", kind: "text", wide: true, pick: { from: "input", when: { key: "kind", equals: "source" } } }] },
    { kind: "bool", key: "keep_unmapped", label: "Keep unmapped fields" },
  ],
  filter: [{ kind: "text", key: "condition", label: "Keep records where", placeholder: "int(salary) > 1000" }],
  join: [
    { kind: "select", key: "type", label: "Join type", options: ["inner", "left", "right", "full"] },
    { kind: "list", key: "left_keys", label: "Left keys", help: "Paired by position with the right keys.", pick: "left" },
    { kind: "list", key: "right_keys", label: "Right keys", pick: "right" },
    { kind: "text", key: "right_prefix", label: "Prefix for clashing right-side fields" },
  ],
  lookup: [
    { kind: "list", key: "keys", label: "Main keys" },
    { kind: "list", key: "ref_keys", label: "Reference keys" },
    { kind: "rows", key: "fields", label: "Fields to bring in",
      cols: [{ key: "ref", label: "Reference field", kind: "text" }, { key: "as", label: "Output name", kind: "text" }] },
    { kind: "select", key: "on_miss", label: "When no match", options: ["null", "reject"] },
  ],
  union: [{ kind: "list", key: "columns", label: "Output columns (optional)", help: "Default: union of input columns.", pick: "*" }],
  aggregate: [
    { kind: "list", key: "group_by", label: "Group by", pick: "" },
    { kind: "rows", key: "aggregations", label: "Aggregations",
      cols: [{ key: "target", label: "Output", kind: "text" }, { key: "func", label: "Function", kind: "select",
        options: ["count", "sum", "min", "max", "avg"] }, { key: "field", label: "Field", kind: "text", pick: { from: "input" } }] },
  ],
  dedupe: [{ kind: "list", key: "keys", label: "Key fields (first record wins)", pick: "" }],
  validate: [
    { kind: "rows", key: "rules", label: "Rules",
      help: "Parameter: regex pattern | allowed values (comma sep.) | max length | type (integer, number, date) | expression.",
      cols: [{ key: "field", label: "Field", kind: "text" }, { key: "kind", label: "Rule", kind: "select", options: RULE_KINDS },
        { key: "param", label: "Parameter", kind: "text" },
        { key: "severity", label: "Severity", kind: "select", options: ["error", "warning", "info"] },
        { key: "action", label: "Action", kind: "select", options: ["reject", "warn", "stop"] }] },
  ],
  route: [
    { kind: "select", key: "mode", label: "Matching", options: ["first", "all"] },
    { kind: "rows", key: "routes", label: "Routes", help: "Each route becomes an output port; unmatched records use 'default'.",
      cols: [{ key: "name", label: "Port name", kind: "text" }, { key: "condition", label: "Condition", kind: "text", wide: true }] },
  ],
};

// Row adapters: UI row shape <-> backend config shape (only where they differ).
type Row = Record<string, unknown>;
const RULE_PARAM: Record<string, string> = { regex: "pattern", allowed: "values", maxlen: "max", type: "type", expr: "expr" };

export const ROW_ADAPTERS: Partial<Record<NodeType, { in: (r: Row) => Row; out: (r: Row) => Row }>> = {
  map: {
    in: (r) => ("expr" in r ? { target: r.target, kind: "expr", value: r.expr }
      : "source" in r ? { target: r.target, kind: "source", value: r.source }
      : { target: r.target, kind: "const", value: r.const ?? "" }),
    out: (r) => {
      const k = r.kind === "expr" ? "expr" : r.kind === "const" ? "const" : "source";
      return { target: r.target ?? "", [k]: r.value ?? "" };
    },
  },
  validate: {
    in: (r) => {
      const kind = String(r.kind ?? "required");
      const p = RULE_PARAM[kind];
      const raw = p ? r[p] : "";
      return { field: r.field ?? "", kind, severity: r.severity ?? "error", action: r.action ?? "reject",
        param: Array.isArray(raw) ? raw.join(",") : String(raw ?? "") };
    },
    out: (r) => {
      const kind = String(r.kind ?? "required");
      const out: Row = { kind, severity: r.severity ?? "error", action: r.action ?? "reject" };
      if (r.field) out.field = r.field;
      const p = RULE_PARAM[kind];
      const v = String(r.param ?? "");
      if (p === "values") out.values = v.split(",").map((s) => s.trim()).filter(Boolean);
      else if (p === "max") out.max = Number(v) || 0;
      else if (p) out[p] = v;
      return out;
    },
  },
};

export function splitList(s: string): string[] {
  return s.split(",").map((x) => x.trim()).filter(Boolean);
}

/** Starter option sets, shown as one-click examples in the designer (purely a UI aid; the server validates). */
export const FBDI_SAMPLE = { kind: "fbdi", code: "AP_INVOICES", description: "Replace with the columns of YOUR Oracle FBDI template",
  files: [{ name: "ApInvoicesInterface.csv", columns: [
    { name: "INVOICE_ID", type: "integer", required: true }, { name: "INVOICE_NUM", type: "string", required: true, max_length: 50 },
    { name: "INVOICE_DATE", type: "date" }, { name: "AMOUNT", type: "number" }] }],
  import: { account: "fin$/payables$/import$", job_name: "/oracle/apps/ess/financials/payables/invoices/transactions,APXIIMPT", parameter_list: "#NULL", job_options: "InterfaceDetails=1,ImportOption=Y" } };
export const HDL_SAMPLE = { kind: "hdl", code: "WORKER_LOAD", description: "Replace with the attributes of YOUR HCM Data Loader business object",
  files: [{ name: "Worker.dat", object: "Worker", operation: "MERGE", columns: [
    { name: "SourceSystemOwner", type: "string", required: true }, { name: "SourceSystemId", type: "string", required: true }, { name: "PersonNumber", type: "string", required: true }] }],
  import: { account: "hcm/dataloader/import" } };

export const OPTION_EXAMPLES: Record<string, Partial<Record<"source" | "target", { label: string; value: Record<string, unknown> }[]>>> = {
  xml: {
    source: [{ label: "Choose the record element (default: the most frequent child element)", value: { record: "person" } }],
    target: [
      { label: "New document: <people><person>…</person></people>", value: { root: "people", record: "person", mode: "overwrite" } },
      { label: "Add records to the existing document", value: { root: "people", record: "person", mode: "append" } },
    ],
  },
  rest: {
    source: [
      { label: "Offset pagination", value: { records_path: "data", page_size: 100, pagination: { type: "offset", limit_param: "limit", offset_param: "offset" } } },
      { label: "Cursor pagination", value: { records_path: "items", pagination: { type: "cursor", cursor_param: "cursor", next_cursor_path: "next_cursor" } } },
      { label: "Next-URL / Link header", value: { records_path: "items", pagination: { type: "next_url", next_path: "next" } } },
    ],
    target: [
      { label: "POST each record (idempotent)", value: { method: "POST", idempotency_header: "Idempotency-Key", duplicate_statuses: [409], id_path: "id" } },
      { label: "PUT by id", value: { method: "PUT", path_template: "/employees/{id}", idempotency_header: "Idempotency-Key" } },
      { label: "Batch POST", value: { mode: "batch", body_key: "items", batch_max: 100, idempotency_header: "Idempotency-Key" } },
    ],
  },
  soap: {
    source: [{ label: "Operation with repeating result", value: { params: {}, result_path: "GetEmployeesResponse/Employee" } }],
    target: [{ label: "One call per record", value: { record_param: "employee" } }],
  },
  fusion: {
    source: [
      { label: "REST resource (use object rest:/hcmRestApi/resources/{api_version}/workers)", value: { q: "", fields: "", page_size: 100 } },
      { label: "BI Publisher report (object bip:/Custom/Report.xdo)", value: { format: "csv", parameters: {} } },
    ],
    target: [
      { label: "FBDI import (object fbdi:TEMPLATE@1)", value: { poll_interval_seconds: 10, timeout_seconds: 3600, warning_policy: "fail" } },
      { label: "HDL load (object hdl:TEMPLATE@1)", value: { poll_interval_seconds: 10, timeout_seconds: 3600 } },
      { label: "Run an ESS job (object ess:submit)", value: { job_package: "/oracle/apps/ess/...", job_def: "JobDefName", parameters: "" } },
    ],
  },
  ebs: {
    source: [
      { label: "ISG service call (object isg:SERVICE/operation)", value: { input: {}, records_path: "OutputParameters" } },
      { label: "Paged ISG call (the operation's own offset/limit parameters)", value: { input: {}, page_size: 100, pagination: { offset_param: "P_OFFSET", limit_param: "P_LIMIT" } } },
    ],
    target: [
      { label: "One ISG call per record (object isg:SERVICE/operation)", value: { record_param: "P_RECORD", input: {} } },
      { label: "One ISG call per chunk (object isg:SERVICE/operation)", value: { batch_param: "P_RECORDS", input: {} } },
      { label: "Run a concurrent program after loading (object request:APP.PROGRAM)", value: { arguments: [], description: "", poll_interval_seconds: 10, timeout_seconds: 3600, warning_policy: "fail" } },
    ],
  },
  sftp: {
    source: [{ label: "Several files by pattern", value: { format: "csv" } }],
    target: [{ label: "Atomic publish (default)", value: { atomic: true, mode: "overwrite" } }],
  },
};

/** Setting / secret names per connector type, offered as suggestions on the Connections page. */
export const CONNECTION_HINTS: Record<string, { settings: string[]; secrets: string[] }> = {
  csv: { settings: ["base_dir"], secrets: [] }, json: { settings: ["base_dir"], secrets: [] }, excel: { settings: ["base_dir"], secrets: [] }, xml: { settings: ["base_dir"], secrets: [] },
  database: { settings: ["mode", "db_type", "host", "port", "database", "service_name", "sid", "instance", "path", "options", "jdbc_url", "tns_alias", "tns_admin", "tns_descriptor",
    "odbc_dsn", "odbc_connection_string", "odbc_dialect", "odbc_driver", "url", "username"], secrets: ["password"] },
  rest: { settings: ["base_url", "auth_type", "username", "api_key_in", "api_key_name", "token_url", "client_id", "scope", "timeout_seconds", "rate_limit_per_second", "max_retries", "test_path", "verify_tls", "ca_bundle", "follow_redirects"],
    secrets: ["token", "password", "api_key", "client_secret"] },
  soap: { settings: ["endpoint_url", "wsdl_url", "soap_version", "namespace", "auth_type", "username", "wss_username", "wss_password_type", "timeout_seconds", "max_retries", "ca_bundle"],
    secrets: ["password", "token", "wss_password", "api_key", "client_secret"] },
  fusion: { settings: ["base_url", "api_version", "auth_type", "username", "token_url", "client_id", "scope", "catalog_version", "catalog_overrides", "test_path", "timeout_seconds", "max_retries", "error_detail"],
    secrets: ["password", "token", "client_secret"] },
  ebs: { settings: ["base_url", "auth_type", "username", "token_url", "client_id", "scope", "responsibility", "resp_application", "security_group", "nls_language", "org_id", "request_service", "catalog_version", "catalog_overrides", "test_path", "timeout_seconds", "max_retries", "ca_bundle"],
    secrets: ["password", "token", "client_secret", "api_key"] },
  sftp: { settings: ["host", "port", "username", "base_dir", "host_key_sha256", "host_key", "timeout_seconds", "max_bytes"], secrets: ["password", "private_key", "passphrase"] },
};

// ---- schema context for mapping suggestions -------------------------------------------------------------------
// Which fields come INTO a Map step and which target it writes OUT to. Only simple, unambiguous shapes are supported:
// the step is fed by one source (possibly through filter/dedupe/validate steps) or by one earlier Map step with known
// outputs, and feeds one target (possibly through the same pass-through steps). Anything else returns a reason instead of
// a guess: joins, lookups, unions, aggregates and routes change the field list in ways the designer cannot know.
const PASS_THROUGH: NodeType[] = ["filter", "dedupe", "validate"];

export type Upstream = { kind: "source"; node: string } | { kind: "names"; names: string[] } | { kind: "none"; reason: string };
export type Downstream = { kind: "target"; node: string } | { kind: "none"; reason: string };
type G = { nodes: { id: string; type: NodeType; config: Record<string, unknown> }[]; edges: { source: string; target: string }[] };

export function upstreamOf(g: G, id: string, depth = 0): Upstream {
  const ins = g.edges.filter((e) => e.target === id);
  if (ins.length !== 1) return { kind: "none", reason: ins.length ? "this step has several inputs" : "this step has no input yet" };
  const up = g.nodes.find((n) => n.id === ins[0].source);
  if (!up) return { kind: "none", reason: "input not found" };
  if (up.type === "source") return { kind: "source", node: up.id };
  if (PASS_THROUGH.includes(up.type) && depth < 20) return upstreamOf(g, up.id, depth + 1);
  if (up.type === "map") {
    if (up.config.keep_unmapped) return { kind: "none", reason: `the earlier step '${up.id}' keeps unmapped fields, so its output fields are not known` };
    const names = ((up.config.mappings as { target?: string }[]) ?? []).map((m) => m.target ?? "").filter(Boolean);
    return names.length ? { kind: "names", names } : { kind: "none", reason: `the earlier step '${up.id}' has no mappings yet` };
  }
  return { kind: "none", reason: `a ${up.type} step feeds this one, which changes its fields in ways the designer cannot know` };
}

export function downstreamOf(g: G, id: string, depth = 0): Downstream {
  const outs = g.edges.filter((e) => e.source === id);
  if (outs.length !== 1) return { kind: "none", reason: outs.length ? "this step feeds several steps" : "connect this step to a target first" };
  const dn = g.nodes.find((n) => n.id === outs[0].target);
  if (!dn) return { kind: "none", reason: "output not found" };
  if (dn.type === "target") return { kind: "target", node: dn.id };
  if (PASS_THROUGH.includes(dn.type) && depth < 20) return downstreamOf(g, dn.id, depth + 1);
  return { kind: "none", reason: `a ${dn.type} step follows, so the target fields cannot be matched directly` };
}

// Database-specific editors: connection settings (host/port, JDBC, Oracle TNS, ODBC, SQLAlchemy URL), database sources (table / view / SQL query), database targets
// (insert / upsert / update), and reference data for lookups and exists / not-exists checks (table, view, SQL query or file). The server validates everything again.
import { useEffect, useState } from "react";
import { api, type Connection } from "../api";
import type { PickerColumn } from "../objectSearch";
import type { FieldCtx } from "../useFieldContext";
import { ColumnSelect, ColumnsSelect, ObjectPicker, type Listing } from "./Pickers";

type Cfg = Record<string, unknown>;
type Opts = Record<string, unknown>;
const str = (v: unknown) => (v === undefined || v === null ? "" : String(v));
const list = (v: unknown): string[] => (Array.isArray(v) ? v.map(String) : typeof v === "string" ? v.split(",").map((s) => s.trim()).filter(Boolean) : []);
const csv = (v: unknown) => list(v).join(", ");
const toList = (s: string) => s.split(",").map((x) => x.trim()).filter(Boolean);
function prune(o: Opts): Opts { const out: Opts = {}; for (const [k, v] of Object.entries(o)) if (v !== "" && v !== undefined && v !== null && !(Array.isArray(v) && !v.length) && v !== false) out[k] = v; return out; }

export interface DbObject { name: string; schema: string | null; kind: "table" | "view" | "file" }
export interface QueryTest { columns: { name: string; type: string; nullable: boolean }[]; rows: Record<string, unknown>[]; truncated: boolean; warnings: string[] }

// ================================================================================================ connection settings
export const DB_MODES = [
  { id: "fields", label: "Host and port" }, { id: "jdbc", label: "JDBC URL" }, { id: "tns", label: "Oracle TNS" },
  { id: "odbc", label: "ODBC (DSN or connection string)" }, { id: "url", label: "SQLAlchemy URL (advanced)" },
];
const DB_TYPES = [["postgresql", "PostgreSQL"], ["oracle", "Oracle"], ["sqlserver", "SQL Server"], ["mysql", "MySQL"], ["mariadb", "MariaDB"], ["sqlite", "SQLite (file)"]];
const PORTS: Record<string, string> = { postgresql: "5432", oracle: "1521", sqlserver: "1433", mysql: "3306", mariadb: "3306" };
const MODE_KEYS: Record<string, string[]> = {
  fields: ["db_type", "host", "port", "database", "service_name", "sid", "instance", "path", "options", "odbc_driver", "protocol"],
  jdbc: ["jdbc_url", "odbc_driver"], tns: ["tns_alias", "tns_admin", "tns_descriptor"], odbc: ["odbc_dsn", "odbc_connection_string", "odbc_dialect"], url: ["url"],
};

/** Edits the NON-secret settings of a database connection. The password is a write-only secret (Secrets below the form). */
export function DatabaseConnectionForm({ settings, onChange }: { settings: Record<string, string>; onChange: (s: Record<string, string>) => void }) {
  const mode = settings.mode || (settings.url ? "url" : "fields");
  const set = (k: string, v: string) => onChange({ ...settings, mode, [k]: v });
  const setMode = (m: string) => {  // keep only the keys that belong to the chosen mode (plus the user name)
    const keep: Record<string, string> = { mode: m };
    for (const k of [...(MODE_KEYS[m] ?? []), "username"]) if (settings[k]) keep[k] = settings[k];
    onChange(keep);
  };
  const t = settings.db_type || "postgresql";
  const f = (k: string, label: string, ph = "", help?: string) => (
    <label key={k}>{label}<input value={settings[k] ?? ""} placeholder={ph} onChange={(e) => set(k, e.target.value)} />{help && <small className="muted">{help}</small>}</label>);
  return (
    <fieldset className="plain" aria-label="Database connection">
      <label>Connect using<select aria-label="Connect using" value={mode} onChange={(e) => setMode(e.target.value)}>{DB_MODES.map((m) => <option key={m.id} value={m.id}>{m.label}</option>)}</select></label>
      {mode === "fields" && <>
        <label>Database<select aria-label="Database type" value={t} onChange={(e) => set("db_type", e.target.value)}>{DB_TYPES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select></label>
        {t === "sqlite" ? f("path", "Database file", "/data/erp.db", "Allowed only inside the directories an administrator lists in UDI_DATABASE_FILE_DIRS.") : <>
          <div className="row">{f("host", "Host", "db.example.com")}{f("port", "Port", PORTS[t])}</div>
          {t === "oracle" ? <div className="row">{f("service_name", "Service name", "ORCLPDB1")}{f("sid", "or SID", "")}</div>
            : f("database", "Database name", t === "sqlserver" ? "(optional) dw" : "hr")}
          {t === "sqlserver" && <div className="row">{f("instance", "Named instance (optional)", "PROD")}{f("odbc_driver", "ODBC driver", "ODBC Driver 18 for SQL Server")}</div>}
          {f("options", "Extra options (optional)", t === "postgresql" ? "sslmode=require" : t === "mysql" || t === "mariadb" ? "ssl_verify_identity=true" : "",
            "Driver options as key=value&key=value. Never put passwords here.")}
        </>}
      </>}
      {mode === "jdbc" && <>
        {f("jdbc_url", "JDBC URL", "jdbc:oracle:thin:@//db.example.com:1521/ORCLPDB1",
          "Supported: oracle:thin, postgresql, sqlserver, mysql, mariadb, sqlite. No Java is used: the address is translated for the native driver. Put the user name and password in their own fields, not in the URL.")}
        {(settings.jdbc_url ?? "").startsWith("jdbc:sqlserver") && f("odbc_driver", "ODBC driver used for SQL Server", "ODBC Driver 18 for SQL Server")}
      </>}
      {mode === "tns" && <>
        <div className="row">{f("tns_alias", "TNS alias", "HRPROD")}{f("tns_admin", "TNS_ADMIN directory", "/opt/oracle/network/admin", "The folder holding tnsnames.ora on the machine that runs the connection.")}</div>
        <label>…or a full connect descriptor<textarea className="mono small" rows={3} value={settings.tns_descriptor ?? ""} placeholder="(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=db.example.com)(PORT=1521))(CONNECT_DATA=(SERVICE_NAME=ORCLPDB1)))"
          onChange={(e) => set("tns_descriptor", e.target.value)} /></label>
        <small className="muted">Oracle connections use python-oracledb in thin mode: no Oracle client installation is needed.</small>
      </>}
      {mode === "odbc" && <>
        {f("odbc_dsn", "Data source name (DSN)", "HR_PROD", "A DSN configured by an administrator on the machine that runs the connection.")}
        <label>…or a connection string<input className="mono" value={settings.odbc_connection_string ?? ""} placeholder="DRIVER={IBM DB2 ODBC DRIVER};HOSTNAME=db2.example.com;PORT=50000;DATABASE=SAMPLE"
          onChange={(e) => set("odbc_connection_string", e.target.value)} /><small className="muted">Without UID/PWD: the user name and password fields are added safely.</small></label>
        <label>SQL dialect<select value={settings.odbc_dialect || "generic"} onChange={(e) => set("odbc_dialect", e.target.value)}>
          <option value="generic">Generic ODBC (any driver)</option><option value="mssql">SQL Server</option></select></label>
      </>}
      {mode === "url" && f("url", "SQLAlchemy URL", "postgresql+psycopg://db.example.com:5432/hr", "Without a password: use the password secret.")}
      {!(mode === "fields" && t === "sqlite") && f("username", "User name", "app_reader", "Give UDI a read-only login for sources; the password goes in Secrets below.")}
    </fieldset>
  );
}

// ================================================================================================ object picker + query test
/** Tables and views of a database connection, or the files of a CSV / JSON / Excel / XML connection (the server decides which: one endpoint). */
export function useObjects(connection: string, environment: string) {
  const [items, setItems] = useState<DbObject[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  useEffect(() => {
    let live = true;
    setItems([]); setError(null); setLoading(false);
    if (!connection || !environment) return;
    setLoading(true);
    api<{ items: DbObject[] }>(`/connections/${connection}/objects?environment=${encodeURIComponent(environment)}&limit=1000`)
      .then((r) => { if (live) setItems(r.items); }).catch((e) => { if (live) setError((e as Error).message); }).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [connection, environment]);
  return { items, error, loading };
}

/** Columns of a table, view, SQL query or file, for the column drop-downs (names and types only: no rows, so flow.design is enough).
 *  A query is described again only when its text or parameters change, and not while it is still being typed (0.6 s pause). */
function useColumns(connection: string, environment: string, object: string, options?: Opts): Listing<PickerColumn> {
  const [state, setState] = useState<Listing<PickerColumn>>({ items: [], error: null, loading: false });
  const relevant = options ? JSON.stringify({ source_type: options.source_type, query: options.query, params: options.params, sheet: options.sheet, record: options.record }) : "";
  useEffect(() => {
    const isQuery = !!options?.query || options?.source_type === "query";
    if (!connection || !environment || !object || (isQuery && !String(options?.query ?? "").trim())) { setState({ items: [], error: null, loading: false }); return; }
    let live = true;
    setState((s) => ({ ...s, loading: true, error: null }));
    const t = setTimeout(() => {
      api<{ fields: PickerColumn[] }>(`/connections/${connection}/discover`, { method: "POST", body: { environment, object, options: options ? JSON.parse(relevant) : {} } })
        .then((r) => { if (live) setState({ items: r.fields, error: null, loading: false }); })
        .catch((e) => { if (live) setState({ items: [], error: (e as Error).message, loading: false }); });
    }, isQuery ? 600 : 150);
    return () => { live = false; clearTimeout(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [connection, environment, object, relevant]);
  return state;
}

function QueryTester({ connection, environment, object, options }: { connection: string; environment: string; object: string; options: Opts }) {
  const [res, setRes] = useState<QueryTest | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function run() {
    setBusy(true); setErr(null); setRes(null);
    try { setRes(await api<QueryTest>(`/connections/${connection}/query-test`, { method: "POST", body: { environment, object: object || "query", options, limit: 10 } })); }
    catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  return (
    <div className="query-test">
      <button type="button" onClick={run} disabled={busy || !connection || !environment}>{busy ? "Running…" : `Test in ${environment || "…"}`}</button>
      {err && <div className="banner bad" role="alert">{err}</div>}
      {res && <>
        {res.warnings.map((w) => <div key={w} className="banner warn small" role="status">{w}</div>)}
        <p className="small muted">{res.columns.length} column(s): {res.columns.map((c) => `${c.name} (${c.type})`).join(", ")}</p>
        <div className="table-scroll"><table className="small" aria-label="Query result sample"><thead><tr>{res.columns.map((c) => <th key={c.name}>{c.name}</th>)}</tr></thead>
          <tbody>{res.rows.map((r, i) => <tr key={i}>{res.columns.map((c) => <td key={c.name}>{r[c.name] === null || r[c.name] === undefined ? <span className="null">null</span> : String(r[c.name])}</td>)}</tr>)}</tbody></table></div>
        <small className="muted">{res.rows.length} row(s) shown{res.truncated ? " (more exist)" : ""}.</small>
      </>}
    </div>
  );
}

function ParamsEditor({ value, onChange }: { value: Opts; onChange: (v: Opts) => void }) {
  const rows = Object.entries(value);
  return (
    <fieldset className="plain"><legend className="small">Query parameters (:name in the SQL)</legend>
      {rows.map(([k, v], i) => (
        <div className="row" key={i}>
          <input aria-label="Parameter name" value={k} onChange={(e) => { const n = Object.fromEntries(rows.map(([a, b], j) => (j === i ? [e.target.value, b] : [a, b]))); onChange(n); }} />
          <input aria-label="Parameter value" className="grow" value={str(v)} onChange={(e) => onChange({ ...value, [k]: e.target.value })} />
          <button type="button" aria-label="Remove parameter" onClick={() => { const n = { ...value }; delete n[k]; onChange(n); }}>✕</button>
        </div>))}
      <button type="button" onClick={() => onChange({ ...value, [`p${rows.length + 1}`]: "" })}>+ Parameter</button>
    </fieldset>
  );
}

// ================================================================================================ source
export function DbSourceEditor({ config, onChange, environment }: { config: Cfg; onChange: (c: Cfg) => void; environment: string }) {
  const o = (config.options as Opts | undefined) ?? {};
  const kind = str(o.source_type) || (o.query ? "query" : "table");
  const conn = str(config.connection);
  const objs = useObjects(conn, environment);
  const cols = useColumns(conn, environment, str(config.object), { ...o, source_type: kind });
  const setOpts = (patch: Opts) => onChange({ ...config, options: prune({ ...o, ...patch }) });
  return (
    <fieldset className="plain" aria-label="Database source">
      <label>Read from<select aria-label="Read from" value={kind} onChange={(e) => {
        const k = e.target.value;
        onChange({ ...config, object: k === "query" ? (str(config.object) && !objs.items.some((x) => x.name === config.object) ? config.object : "query") : (config.object === "query" ? "" : config.object),
          options: prune({ ...o, source_type: k, query: k === "query" ? o.query : undefined, params: k === "query" ? o.params : undefined, columns: k === "query" ? undefined : o.columns }) });
      }}><option value="table">Table</option><option value="view">View</option><option value="query">SQL query</option></select></label>
      {kind !== "query" ? <>
        <ObjectPicker label={kind === "view" ? "View" : "Table"} kind={kind as "table" | "view"} objects={objs} value={str(config.object)} onChange={(v) => onChange({ ...config, object: v })} />
        <ColumnsSelect label="Columns (optional)" value={list(o.columns)} onChange={(v) => setOpts({ columns: v })} columns={cols} placeholder="all columns"
          hint={list(o.columns).length ? `${list(o.columns).length} of ${cols.items.length || "?"} column(s) read.` : undefined} />
      </> : <>
        <label>Name for this query<input value={str(config.object)} onChange={(e) => onChange({ ...config, object: e.target.value })} placeholder="active_customers" /></label>
        <label>SQL (one read-only SELECT)<textarea className="mono small" rows={7} spellCheck={false} value={str(o.query)} placeholder={"SELECT c.id, c.name, c.country\nFROM customers c\nWHERE c.updated_at >= :since"}
          onChange={(e) => setOpts({ query: e.target.value })} />
          <small className="muted">Values go in as :parameters, never typed into the SQL. Only SELECT/WITH is accepted, and it runs read-only; give the connection a read-only login.</small></label>
        <ParamsEditor value={(o.params as Opts | undefined) ?? {}} onChange={(p) => setOpts({ params: Object.keys(p).length ? p : undefined })} />
      </>}
      <ColumnsSelect label="Order by" value={list(o.order_by)} onChange={(v) => setOpts({ order_by: v })} columns={cols}
        placeholder={kind === "table" ? "(primary key)" : "unique column(s), e.g. id"}
        hint="A stable order lets an interrupted run restart exactly where it stopped. Tables default to their primary key." />
      <QueryTester connection={conn} environment={environment} object={str(config.object)} options={{ ...o, source_type: kind }} />
    </fieldset>
  );
}

// ================================================================================================ target
export function DbTargetEditor({ config, onChange, environment }: { config: Cfg; onChange: (c: Cfg) => void; environment: string }) {
  const o = (config.options as Opts | undefined) ?? {};
  const op = str(o.operation) || "insert";
  const conn = str(config.connection);
  const objs = useObjects(conn, environment);
  const cols = useColumns(op !== "insert" ? conn : "", environment, str(config.object));
  const setOpts = (patch: Opts) => onChange({ ...config, options: prune({ ...o, ...patch }) });
  return (
    <fieldset className="plain" aria-label="Database target">
      <ObjectPicker label="Table" kind="table" objects={objs} value={str(config.object)} onChange={(v) => onChange({ ...config, object: v })} />
      <label>Write method<select aria-label="Write method" value={op} onChange={(e) => setOpts({ operation: e.target.value === "insert" ? undefined : e.target.value })}>
        <option value="insert">Insert new rows</option><option value="upsert">Upsert (update if the key exists, else insert)</option><option value="update">Update existing rows only</option></select></label>
      {op !== "insert" && <ColumnsSelect label="Key columns" value={list(o.key_columns)} onChange={(v) => setOpts({ key_columns: v })} columns={cols} placeholder="(primary key)"
        hint="Rows are matched on these columns. Empty: the table's primary key." />}
      <label>When the database refuses a row<select value={str(o.on_row_error) || "reject"} onChange={(e) => setOpts({ on_row_error: e.target.value === "reject" ? undefined : e.target.value })}>
        <option value="reject">Reject that row (it appears in the run's errors) and write the rest</option><option value="fail_chunk">Fail the whole chunk (nothing of it is written)</option></select></label>
      <label>Date formats accepted besides YYYY-MM-DD (optional)<input value={csv(o.date_formats)} placeholder="%d/%m/%Y, %m-%d-%Y" onChange={(e) => setOpts({ date_formats: toList(e.target.value) })} /></label>
      <label className="check"><input type="checkbox" checked={!!o.replace_all_rows} onChange={(e) => setOpts({ replace_all_rows: e.target.checked })} />Replace all rows: delete every existing row first</label>
      {!!o.replace_all_rows && <div className="banner warn small" role="note">Every row of {str(config.object) || "the table"} is deleted once per run (in the same transaction as the first rows written), including when the source is empty.</div>}
      <small className="muted">Values are converted to each column's type; a value that cannot fit (wrong type, too long, missing where required) is rejected with a reason.</small>
    </fieldset>
  );
}

// ================================================================================================ reference (lookup / exists checks)
export interface RefSpec { connection?: string; object?: string; options?: Opts; key_columns?: string[] }

/** Columns of a reference (lookup / exists check): a table, view or query of a database connection, or a file. */
function useReferenceColumns(ref: RefSpec, environment: string) {
  return useColumns(ref.connection ?? "", environment, ref.object ?? "", ref.options);
}

export function ReferenceEditor({ value, onChange, connections, environment, keyLabel = "Reference key column(s)" }: { value: RefSpec; onChange: (v: RefSpec) => void;
  connections: Connection[]; environment: string; keyLabel?: string }) {
  const c = connections.find((x) => x.code === value.connection);
  const isDb = c?.connector_type === "database";
  const o = value.options ?? {};
  const kind = isDb ? (o.query !== undefined ? "query" : "object") : "object";
  const objs = useObjects(isDb ? value.connection ?? "" : "", environment);
  const cols = useReferenceColumns(value, environment);
  const set = (p: Partial<RefSpec>) => onChange({ ...value, ...p });
  return (
    <div className="ref-editor">
      <label>Reference connection<select aria-label="Reference connection" value={value.connection ?? ""} onChange={(e) => set({ connection: e.target.value, options: undefined })}>
        <option value="">— select —</option>{connections.map((x) => <option key={x.code} value={x.code}>{x.name} ({x.connector_type})</option>)}</select></label>
      {isDb && <label>Reference is a<select aria-label="Reference kind" value={kind} onChange={(e) => set({ options: e.target.value === "query" ? { query: "" } : undefined, object: e.target.value === "query" ? "reference_query" : "" })}>
        <option value="object">Table or view</option><option value="query">SQL query</option></select></label>}
      {kind === "object" ? (isDb
          ? <ObjectPicker label="Table or view" objects={objs} value={value.object ?? ""} onChange={(v) => set({ object: v })} />
          : <label>File or object<input value={value.object ?? ""} onChange={(e) => set({ object: e.target.value })} placeholder="countries.csv" /></label>)
        : <>
          <label>SQL<textarea className="mono small" rows={4} value={str(o.query)} spellCheck={false} placeholder="SELECT code FROM customers WHERE status = :s" onChange={(e) => set({ options: { ...o, query: e.target.value } })} /></label>
          <ParamsEditor value={(o.params as Opts | undefined) ?? {}} onChange={(p) => set({ options: prune({ ...o, params: Object.keys(p).length ? p : undefined, query: o.query ?? "" }) })} />
        </>}
      <ColumnsSelect label={keyLabel} value={value.key_columns ?? []} onChange={(v) => set({ key_columns: v })} columns={cols} placeholder="code" />
      {isDb ? <small className="muted">Answered from the database for each batch of records, so large reference tables are fine. Numbers match whatever their text form ("42" = 42); codes match exactly.</small>
        : value.connection ? <small className="muted">Read once per run (up to 200,000 rows).</small> : null}
    </div>
  );
}

// ================================================================================================ lookup node
export function LookupEditor({ config, onChange, connections, environment, fieldCtx }: { config: Cfg; onChange: (c: Cfg) => void; connections: Connection[]; environment: string; fieldCtx?: FieldCtx }) {
  const fromConn = !!config.reference;
  const ref = (config.reference as RefSpec | undefined) ?? {};
  const fields = (config.fields as { ref: string; as?: string; default?: string }[] | undefined) ?? [];
  const set = (p: Cfg) => onChange({ ...config, ...p });
  const refCols = useReferenceColumns(fromConn ? ref : {}, environment);
  return (
    <fieldset className="plain" aria-label="Lookup">
      <label>Reference data comes from<select aria-label="Reference data comes from" value={fromConn ? "connection" : "input"} onChange={(e) => set({ reference: e.target.value === "connection" ? {} : undefined })}>
        <option value="input">A step connected to the "ref" input</option><option value="connection">A connection (table, view, SQL query or file)</option></select></label>
      {fieldCtx ? <ColumnsSelect label="Record field(s) to match" value={list(config.keys)} onChange={(v) => set({ keys: v })} columns={fieldCtx.input("main")} placeholder="department_id" />
        : <label>Record field(s) to match<input value={csv(config.keys)} placeholder="department_id" onChange={(e) => set({ keys: toList(e.target.value) })} /></label>}
      {fromConn
        ? <ReferenceEditor value={{ ...ref, key_columns: list(config.ref_keys) }} connections={connections} environment={environment}
            onChange={(v) => { const { key_columns, ...rest } = v; set({ reference: rest, ref_keys: key_columns ?? [] }); }} />
        : fieldCtx ? <ColumnsSelect label="Reference key field(s)" value={list(config.ref_keys)} onChange={(v) => set({ ref_keys: v })} columns={fieldCtx.input("ref")} placeholder="department_id" />
        : <label>Reference key field(s)<input value={csv(config.ref_keys)} placeholder="department_id" onChange={(e) => set({ ref_keys: toList(e.target.value) })} /></label>}
      <fieldset><legend>Fields to bring in</legend>
        {fields.map((f, i) => (
          <div className="rowcard" key={i}>
            {fromConn
              ? <ColumnSelect label="Reference field" value={f.ref ?? ""} columns={refCols} hint=""
                  onChange={(v) => set({ fields: fields.map((x, j) => (j === i ? { ...x, ref: v } : x)) })} />
              : fieldCtx ? <ColumnSelect label="Reference field" value={f.ref ?? ""} columns={fieldCtx.input("ref")} hint=""
                  onChange={(v) => set({ fields: fields.map((x, j) => (j === i ? { ...x, ref: v } : x)) })} />
              : <label>Reference field<input value={f.ref ?? ""} onChange={(e) => set({ fields: fields.map((x, j) => (j === i ? { ...x, ref: e.target.value } : x)) })} /></label>}
            <label>Output name<input value={f.as ?? ""} onChange={(e) => set({ fields: fields.map((x, j) => (j === i ? { ...x, as: e.target.value } : x)) })} /></label>
            {config.on_miss === "default" && <label>Default<input value={f.default ?? ""} onChange={(e) => set({ fields: fields.map((x, j) => (j === i ? { ...x, default: e.target.value } : x)) })} /></label>}
            <button type="button" onClick={() => set({ fields: fields.filter((_, j) => j !== i) })}>Remove</button>
          </div>))}
        <button type="button" onClick={() => set({ fields: [...fields, { ref: "", as: "" }] })}>+ Add</button>
      </fieldset>
      <label>When no reference row matches<select aria-label="When no reference row matches" value={str(config.on_miss) || "null"} onChange={(e) => set({ on_miss: e.target.value })}>
        <option value="null">Keep the record, leave the fields empty</option><option value="default">Keep the record, use default values</option><option value="reject">Reject the record</option></select></label>
      {fromConn && <label>When several reference rows match<select value={str(config.on_multiple) || "first"} onChange={(e) => set({ on_multiple: e.target.value })}>
        <option value="first">Use the first</option><option value="reject">Reject the record (ambiguous reference data)</option></select></label>}
    </fieldset>
  );
}

// ================================================================================================ validation rules
const SIMPLE = ["required", "regex", "allowed", "maxlen", "type", "expr"] as const;
const KINDS: [string, string][] = [["required", "Required"], ["regex", "Matches pattern"], ["allowed", "One of (static list)"], ["maxlen", "Maximum length"], ["type", "Type"],
  ["expr", "Expression"], ["exists", "Exists in (table / view / SQL / file)"], ["not_exists", "Does NOT exist in (duplicate check)"]];
const PARAM: Record<string, string> = { regex: "pattern", allowed: "values", maxlen: "max", type: "type", expr: "expr" };
type Rule = Record<string, unknown>;

export function ValidateRulesEditor({ rules, onChange, connections, environment, fieldCtx }: { rules: Rule[]; onChange: (r: Rule[]) => void; connections: Connection[]; environment: string; fieldCtx?: FieldCtx }) {
  const set = (i: number, p: Rule) => onChange(rules.map((r, j) => (j === i ? prune({ ...r, ...p }) as Rule : r)));
  const param = (r: Rule) => { const p = PARAM[str(r.kind)]; const v = p ? r[p] : ""; return Array.isArray(v) ? v.join(",") : str(v); };
  return (
    <fieldset><legend>Rules</legend>
      {rules.map((r, i) => {
        const kind = str(r.kind) || "required";
        const isRef = kind === "exists" || kind === "not_exists";
        return (
          <div className="rowcard" key={i} aria-label={`Rule ${i + 1}`}>
            <div className="row">
              {fieldCtx
                ? (isRef ? <ColumnsSelect label="Field(s)" value={list(r.fields ?? r.field)} columns={fieldCtx.input()} onChange={(v) => set(i, { fields: v, field: undefined })} />
                  : <ColumnSelect label="Field(s)" value={str(r.field)} columns={fieldCtx.input()} hint="" onChange={(v) => set(i, { field: v })} />)
                : <label>Field(s)<input value={isRef ? list(r.fields ?? r.field).join(", ") : str(r.field)} onChange={(e) => isRef ? set(i, { fields: toList(e.target.value), field: undefined }) : set(i, { field: e.target.value })} /></label>}
              <label>Rule<select aria-label="Rule kind" value={kind} onChange={(e) => { const k = e.target.value; const keep: Rule = { kind: k, severity: r.severity, action: r.action, code: r.code, message: r.message };
                if (k === "exists" || k === "not_exists") { keep.fields = list(r.fields ?? r.field); keep.reference = r.reference ?? {}; } else keep.field = list(r.fields ?? r.field)[0] ?? r.field;
                onChange(rules.map((x, j) => (j === i ? prune(keep) as Rule : x))); }}>
                {KINDS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select></label>
            </div>
            {(SIMPLE as readonly string[]).includes(kind) && kind !== "required" && (
              <label>{kind === "allowed" ? "Allowed values (comma separated)" : kind === "maxlen" ? "Maximum length" : kind === "type" ? "Type (integer, number, date)" : kind === "regex" ? "Pattern" : "Expression"}
                <input value={param(r)} onChange={(e) => { const p = PARAM[kind]; const v = e.target.value;
                  set(i, { [p]: p === "values" ? toList(v) : p === "max" ? Number(v) || 0 : v }); }} /></label>)}
            {isRef && <ReferenceEditor value={(r.reference as RefSpec | undefined) ?? {}} connections={connections} environment={environment}
              keyLabel="Matched against reference column(s)" onChange={(v) => set(i, { reference: v })} />}
            <div className="row">
              <label>Severity<select value={str(r.severity) || "error"} onChange={(e) => set(i, { severity: e.target.value })}>{["error", "warning", "info"].map((x) => <option key={x}>{x}</option>)}</select></label>
              <label>Action<select value={str(r.action) || "reject"} onChange={(e) => set(i, { action: e.target.value })}>{["reject", "warn", "stop"].map((x) => <option key={x}>{x}</option>)}</select></label>
              <label>Error code (optional)<input value={str(r.code)} placeholder={`VALIDATION_${kind.toUpperCase()}`} onChange={(e) => set(i, { code: e.target.value })} /></label>
            </div>
            <label>Message (optional)<input value={str(r.message)} onChange={(e) => set(i, { message: e.target.value })} /></label>
            <button type="button" onClick={() => onChange(rules.filter((_, j) => j !== i))}>Remove rule</button>
          </div>
        );
      })}
      <button type="button" onClick={() => onChange([...rules, { kind: "required", severity: "error", action: "reject" }])}>+ Add rule</button>
    </fieldset>
  );
}

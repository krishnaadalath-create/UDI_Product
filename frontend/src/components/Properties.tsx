import { useEffect, useState } from "react";
import { FORMS, OPTION_EXAMPLES, ROW_ADAPTERS, splitList, type Col, type Field, type NodeType } from "../flowModel";
import { api, type Connection, type ManagedFile, type TemplateSummary } from "../api";
import { useLoad } from "./ui";
import { SuggestPanel, type SuggestInputs } from "./SuggestPanel";
import { DbSourceEditor, DbTargetEditor, LookupEditor, ValidateRulesEditor, useObjects } from "./DatabaseEditors";
import { ColumnSelect, ColumnsSelect, ObjectPicker } from "./Pickers";
import type { FieldCtx } from "../useFieldContext";
import type { PickerObject } from "../objectSearch";

type Cfg = Record<string, unknown>;

/** Source object for a managed_files connection: a drop-down of the uploaded files (a name always means its latest upload; #id means exactly that file). */
function FileObjectField({ label, value, onChange, help }: { label: string; value: string; onChange: (v: string) => void; help?: string }) {
  const files = useLoad(() => api<{ items: ManagedFile[] }>("/files?limit=200&sort=name&order=asc"), []);
  const items: PickerObject[] = [...new Set((files.data?.items ?? []).map((f) => f.name))].map((name) => ({ name, schema: null, kind: "file" as const }));
  return <ObjectPicker label={label} kind="file" value={value} onChange={onChange} objects={{ items, error: files.error, loading: files.loading }}
    placeholder="Search an uploaded file, or type #file-id" hint={help ?? "A name means the most recent upload with that name; #id means exactly that file."} />;
}

/** The connection types whose files the server can list (the folder of a CSV / JSON / Excel / XML connection). */
const FILE_LISTING = ["csv", "json", "excel", "xml"];

/** Source or target object for a file connection: a drop-down of the files in its folder. A new output file can simply be typed. */
function ConnectionFileField({ connection, environment, label, value, onChange, placeholder, isTarget }: { connection: string; environment: string; label: string; value: string;
  onChange: (v: string) => void; placeholder?: string; isTarget: boolean }) {
  const objs = useObjects(connection, environment);
  return <ObjectPicker label={label} kind="file" value={value} onChange={onChange} objects={objs} placeholder={placeholder}
    hint={isTarget ? "Pick a file to write over or add to, or type a new file name." : undefined} />;
}

function ListInput({ label, value, onCommit, help }: { label: string; value: string[]; onCommit: (v: string[]) => void; help?: string }) {
  const [raw, setRaw] = useState(value.join(", "));
  useEffect(() => setRaw(value.join(", ")), [value.join("|")]); // eslint-disable-line react-hooks/exhaustive-deps
  return <label>{label}<input value={raw} onChange={(e) => setRaw(e.target.value)} onBlur={() => onCommit(splitList(raw))} />
    {help && <small className="muted">{help}</small>}</label>;
}

function JsonInput({ label, help, value, onCommit, examples }: { label: string; help?: string; value: unknown; onCommit: (v: unknown) => void;
  examples: { label: string; value: Record<string, unknown> }[] }) {
  const show = (v: unknown) => (v && typeof v === "object" && Object.keys(v as object).length ? JSON.stringify(v, null, 2) : "");
  const [raw, setRaw] = useState(show(value));
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => { setRaw(show(value)); setErr(null); }, [JSON.stringify(value)]); // eslint-disable-line react-hooks/exhaustive-deps
  function commit(text: string) {
    if (!text.trim()) { setErr(null); onCommit(undefined); return; }
    try {
      const v = JSON.parse(text);
      if (v === null || typeof v !== "object" || Array.isArray(v)) throw new Error("must be a JSON object");
      setErr(null); onCommit(v);
    } catch (e) { setErr(`Not valid JSON: ${(e as Error).message}`); }
  }
  return (
    <label>{label}
      <textarea className="mono small" rows={6} spellCheck={false} aria-invalid={!!err} value={raw} onChange={(e) => setRaw(e.target.value)} onBlur={() => commit(raw)} />
      {err && <small className="err" role="alert">{err}</small>}
      {help && <small className="muted">{help}</small>}
      {examples.length > 0 && <span className="row">{examples.map((x) => <button type="button" key={x.label} onClick={() => { const t = JSON.stringify(x.value, null, 2); setRaw(t); commit(t); }}>{x.label}</button>)}</span>}
    </label>
  );
}

function RowsEditor({ field, type, value, onChange, fieldCtx }: { field: Extract<Field, { kind: "rows" }>; type: NodeType; value: Cfg[]; onChange: (v: Cfg[]) => void; fieldCtx?: FieldCtx }) {
  const ad = ROW_ADAPTERS[type];
  const rows = value.map((r) => (ad ? ad.in(r) : r));
  const emit = (next: Cfg[]) => onChange(next.map((r) => (ad ? ad.out(r) : r)));
  const blank = (): Cfg => Object.fromEntries(field.cols.map((c: Col) => [c.key, c.kind === "select" ? c.options![0] : ""]));
  return (
    <fieldset><legend>{field.label}</legend>
      {field.help && <small className="muted">{field.help}</small>}
      {rows.map((r, i) => (
        <div className="rowcard" key={i}>
          {field.cols.map((c) => c.kind === "select"
            ? <label key={c.key}>{c.label}<select value={String(r[c.key] ?? "")} onChange={(e) => emit(rows.map((x, j) => j === i ? { ...x, [c.key]: e.target.value } : x))}>
              {c.options!.map((o) => <option key={o}>{o}</option>)}</select></label>
            : c.pick && fieldCtx && (!c.pick.when || String(r[c.pick.when.key] ?? "") === c.pick.when.equals)  // a field of the incoming records, or a column of the target
              ? <ColumnSelect key={c.key} label={c.label} value={String(r[c.key] ?? "")} columns={c.pick.from === "target" ? fieldCtx.target : fieldCtx.input()}
                  onChange={(v) => emit(rows.map((x, j) => j === i ? { ...x, [c.key]: v } : x))} />
              : <label key={c.key}>{c.label}<input value={String(r[c.key] ?? "")} onChange={(e) => emit(rows.map((x, j) => j === i ? { ...x, [c.key]: e.target.value } : x))} /></label>)}
          <button type="button" onClick={() => emit(rows.filter((_, j) => j !== i))}>Remove</button>
        </div>))}
      <button type="button" onClick={() => emit([...rows, blank()])}>+ Add</button>
    </fieldset>
  );
}

export function Properties({ id, type, config, connections, disabled, onChange, onDelete, onRename, loadSuggestions, environment = "", fieldCtx }: {
  id: string; type: NodeType; config: Cfg; connections: Connection[]; disabled: boolean; loadSuggestions?: () => Promise<SuggestInputs>; environment?: string; fieldCtx?: FieldCtx;
  onChange: (c: Cfg) => void; onDelete: () => void; onRename: (newId: string) => string | null;
}) {
  const [name, setName] = useState(id);
  const [nameErr, setNameErr] = useState<string | null>(null);
  useEffect(() => { setName(id); setNameErr(null); }, [id]);
  const set = (k: string, v: unknown) => onChange({ ...config, [k]: v });
  const isDb = (type === "source" || type === "target") && connections.find((c) => c.code === config.connection)?.connector_type === "database";
  const custom = type === "lookup" || type === "validate";  // these node types have their own editors (database / file references, exists checks)
  const fields = FORMS[type].filter((f) => !custom && !(isDb && (f.key === "object" || f.key === "options")));
  return (
    <fieldset disabled={disabled} className="plain props">
      <label>Node id<input value={name} onChange={(e) => setName(e.target.value)} aria-invalid={!!nameErr}
        onBlur={() => { if (name !== id) { const e = onRename(name); setNameErr(e); if (e) setName(id); } }} />
        {nameErr && <small className="err">{nameErr}</small>}</label>
      {fields.map((f) => {
        const v = config[f.key];
        switch (f.kind) {
          case "text": if (f.key === "object" && (type === "source" || type === "target")) {
            const ct = connections.find((c) => c.code === config.connection)?.connector_type ?? "";
            if (type === "source" && ct === "managed_files") return <FileObjectField key={f.key} label={f.label} value={String(v ?? "")} onChange={(x) => set(f.key, x)} />;
            if (FILE_LISTING.includes(ct)) return <ConnectionFileField key={f.key} connection={String(config.connection)} environment={environment} label={f.label} value={String(v ?? "")}
              onChange={(x) => set(f.key, x)} placeholder={f.placeholder} isTarget={type === "target"} />;
          }
          return <label key={f.key}>{f.label}<input value={String(v ?? "")} placeholder={f.placeholder} onChange={(e) => set(f.key, e.target.value)} />
            {f.help && <small className="muted">{f.help}</small>}</label>;
          case "select": return <label key={f.key}>{f.label}<select value={String(v ?? f.options[0])} onChange={(e) => set(f.key, e.target.value)}>
            {f.options.map((o) => <option key={o}>{o}</option>)}</select></label>;
          case "bool": return <label key={f.key} className="check"><input type="checkbox" checked={!!v} onChange={(e) => set(f.key, e.target.checked)} />{f.label}</label>;
          case "list": return f.pick !== undefined && fieldCtx
            ? <ColumnsSelect key={f.key} label={f.label} hint={f.help} value={(v as string[] | undefined) ?? []} onChange={(x) => set(f.key, x)} columns={fieldCtx.input(f.pick || undefined)} />
            : <ListInput key={f.key} label={f.label} help={f.help} value={(v as string[] | undefined) ?? []} onCommit={(x) => set(f.key, x)} />;
          case "connection": return <label key={f.key}>{f.label}<select value={String(v ?? "")} onChange={(e) => set(f.key, e.target.value)}>
            <option value="">— select —</option>{connections.map((c) => <option key={c.code} value={c.code}>{c.name} ({c.connector_type})</option>)}</select></label>;
          case "json": {
            const ct = connections.find((c) => c.code === config.connection)?.connector_type ?? "";
            const role = type === "target" ? "target" : "source";
            return <JsonInput key={f.key} label={f.label} help={f.help} value={v} examples={OPTION_EXAMPLES[ct]?.[role] ?? []} onCommit={(x) => {
              const next = { ...config }; if (x === undefined) delete next[f.key]; else next[f.key] = x; onChange(next);
            }} />;
          }
          case "rows": return <RowsEditor key={f.key} field={f} type={type} value={(v as Cfg[] | undefined) ?? []} onChange={(x) => set(f.key, x)} fieldCtx={fieldCtx} />;
        }
      })}
      {isDb && type === "source" && <DbSourceEditor config={config} onChange={onChange} environment={environment} />}
      {isDb && type === "target" && <DbTargetEditor config={config} onChange={onChange} environment={environment} />}
      {type === "lookup" && <LookupEditor config={config} onChange={onChange} connections={connections} environment={environment} fieldCtx={fieldCtx} />}
      {type === "validate" && <ValidateRulesEditor rules={(config.rules as Record<string, unknown>[] | undefined) ?? []} onChange={(r) => set("rules", r)} connections={connections} environment={environment} fieldCtx={fieldCtx} />}
      {type === "map" && loadSuggestions && !disabled && <SuggestPanel config={config} onChange={onChange} load={loadSuggestions} />}
      {type === "map" && <TemplatePanel config={config} onChange={onChange} />}
      <button type="button" className="danger" onClick={onDelete}>Delete node</button>
    </fieldset>
  );
}

type Ref = { code: string; version: number };
const sameMappings = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

/** Apply / update / save-as a mapping template on a Map step. Mappings are COPIED into the step; `template_ref` records where they came from. */
function TemplatePanel({ config, onChange }: { config: Cfg; onChange: (c: Cfg) => void }) {
  const ref = config.template_ref as Ref | undefined;
  const [list, setList] = useState<TemplateSummary[]>([]);
  const [pick, setPick] = useState("");
  const [refInfo, setRefInfo] = useState<TemplateSummary | null>(null);
  const [saving, setSaving] = useState(false);
  const [code, setCode] = useState(""); const [name, setName] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  useEffect(() => { api<{ items: TemplateSummary[] }>("/mapping-templates").then((r) => setList(r.items)).catch(() => setList([])); }, []);
  useEffect(() => { setRefInfo(null); if (ref?.code) api<TemplateSummary>(`/mapping-templates/${ref.code}`).then(setRefInfo).catch(() => setRefInfo(null)); }, [ref?.code]); // eslint-disable-line react-hooks/exhaustive-deps
  const have = ((config.mappings as unknown[] | undefined) ?? []).length > 0;
  const pinned = refInfo?.versions?.find((v) => v.version === ref?.version);
  const modified = !!(pinned && (!sameMappings(pinned.mappings, config.mappings ?? []) || pinned.keep_unmapped !== !!config.keep_unmapped));

  async function apply(codeToApply: string, version?: number) {
    setMsg(null);
    const t = await api<TemplateSummary>(`/mapping-templates/${codeToApply}`);
    const v = t.versions!.find((x) => x.version === (version ?? t.latest_version))!;
    if (have && !window.confirm(`Replace this step's ${(config.mappings as unknown[]).length} mapping(s) with ${t.name} v${v.version}?`)) return;
    onChange({ ...config, mappings: v.mappings, keep_unmapped: v.keep_unmapped, template_ref: { code: t.code, version: v.version } });
    setPick(""); setMsg(`Applied ${t.name} v${v.version}.`);
  }
  async function saveAs() {
    setMsg(null);
    try {
      const t = await api<TemplateSummary>("/mapping-templates", { method: "POST", body: { code, name, mappings: config.mappings ?? [], keep_unmapped: !!config.keep_unmapped } });
      onChange({ ...config, template_ref: { code: t.code, version: 1 } }); setSaving(false); setCode(""); setName(""); setList([...list, t]); setMsg(`Saved as template ${t.code} v1.`);
    } catch (e) { setMsg((e as Error).message); }
  }
  return (
    <fieldset className="plain" aria-label="Mapping template">
      <legend>Mapping template</legend>
      {ref ? (
        <p className="small">Based on <strong>{refInfo?.name ?? ref.code}</strong> v{ref.version}{modified ? <span className="badge warn"> edited since applied</span> : pinned ? <span className="badge ok"> unchanged</span> : null}
          {refInfo && refInfo.latest_version > ref.version && <> · <button type="button" onClick={() => apply(ref.code)}>Update to v{refInfo.latest_version}</button></>}
          {" "}<button type="button" onClick={() => { const n = { ...config }; delete n.template_ref; onChange(n); }}>Detach</button></p>)
        : <p className="small muted">Not based on a template.</p>}
      <label>Apply a template<select value={pick} onChange={(e) => { setPick(e.target.value); if (e.target.value) apply(e.target.value); }}>
        <option value="">— choose —</option>{list.map((t) => <option key={t.code} value={t.code}>{t.name} (v{t.latest_version})</option>)}</select></label>
      {!saving ? <button type="button" disabled={!have} onClick={() => setSaving(true)}>Save as template…</button> : (
        <div className="row"><label>Code<input value={code} onChange={(e) => setCode(e.target.value)} placeholder="customer-master" /></label>
          <label>Name<input value={name} onChange={(e) => setName(e.target.value)} /></label>
          <button type="button" className="primary" disabled={!code || !name} onClick={saveAs}>Save</button><button type="button" onClick={() => setSaving(false)}>Cancel</button></div>)}
      {msg && <small role="status">{msg}</small>}
    </fieldset>
  );
}

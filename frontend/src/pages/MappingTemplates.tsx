import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { ApiError, api, type MapRow, type TemplateSummary } from "../api";
import { useAuth } from "../auth";
import { MappingEditor } from "../components/MappingEditor";
import { Empty, ErrorBanner, fmtTime, useLoad } from "../components/ui";

interface TestResult { output: Record<string, unknown>[]; rejected: { message: string; input: unknown }[]; rows_in: number; rows_out: number }

export function MappingTemplatesPage() {
  const { can } = useAuth();
  const canEdit = can("flow.design");
  const [archived, setArchived] = useState(false);
  const list = useLoad(() => api<{ items: TemplateSummary[] }>(`/mapping-templates?include_archived=${archived}`), [archived]);
  const [open, setOpen] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);

  const guard = async (fn: () => Promise<unknown>, ok?: string) => {
    setErr(null); setMsg(null);
    try { await fn(); list.reload(); if (ok) setMsg(ok); } catch (x) {
      const e = x as ApiError; setErr(e.problems?.length ? `${e.message} (${e.problems.length} problem${e.problems.length > 1 ? "s" : ""})` : e.message);
    }
  };
  async function importFile(f: File | undefined) {
    if (!f) return;
    await guard(async () => { const doc = JSON.parse(await f.text()); const t = await api<TemplateSummary>("/mapping-templates/import", { method: "POST", body: { document: doc } }); setOpen(t.code); }, "Imported.");
  }

  return (
    <div className="page">
      <div className="row"><h1>Mapping templates</h1><div className="grow" />
        <label className="check"><input type="checkbox" checked={archived} onChange={(e) => setArchived(e.target.checked)} />Show archived</label>
        {canEdit && <><label className="button">Import…<input type="file" accept="application/json,.json" hidden onChange={(e) => { importFile(e.target.files?.[0]); e.target.value = ""; }} /></label>
          <button className="primary" onClick={() => setCreating(true)}>New template</button></>}</div>
      <p className="muted">Reusable field mappings. Apply one to a Map step in an integration: the mappings are <em>copied</em> into the step, so changing or archiving a template never alters an integration that was already published.</p>
      <ErrorBanner error={err ?? list.error} />
      {msg && <div className="banner ok" role="status">{msg}</div>}
      {creating && <TemplateForm title="New template" onCancel={() => setCreating(false)} onSave={(b) => guard(async () => { const t = await api<TemplateSummary>("/mapping-templates", { method: "POST", body: b }); setCreating(false); setOpen(t.code); }, "Template created.")} />}
      {list.loading && !list.data ? <p>Loading…</p> : !list.data?.items.length ? <Empty title="No templates yet">Create one, or use “Save as template” on a Map step in the designer.</Empty> : (
        <table><thead><tr><th>Template</th><th>Version</th><th>Mappings</th><th>Used by</th><th>Updated</th><th /></tr></thead>
          <tbody>{list.data.items.map((t) => (
            <tr key={t.code}><td>{t.name}<br /><span className="mono small muted">{t.code}</span>{t.archived && <span className="badge neutral"> archived</span>}</td>
              <td>v{t.latest_version}</td><td>{t.mapping_count}</td><td>{t.used_by} step(s)</td><td>{fmtTime(t.updated_at)}</td>
              <td><button aria-expanded={open === t.code} onClick={() => setOpen(open === t.code ? null : t.code)}>Open</button></td></tr>))}</tbody></table>)}
      {open && <Detail key={open} code={open} canEdit={canEdit} guard={guard} onChanged={list.reload} />}
    </div>
  );
}

function TemplateForm({ title, onSave, onCancel }: { title: string; onCancel: () => void; onSave: (b: { code: string; name: string; description: string; mappings: MapRow[]; keep_unmapped: boolean }) => void }) {
  const [code, setCode] = useState(""); const [name, setName] = useState(""); const [description, setDescription] = useState("");
  const [rows, setRows] = useState<MapRow[]>([{ target: "", source: "" }]); const [keep, setKeep] = useState(false);
  return (
    <form className="card form" aria-label={title} onSubmit={(e: FormEvent) => { e.preventDefault(); onSave({ code, name, description, mappings: rows, keep_unmapped: keep }); }}>
      <h2>{title}</h2>
      <label>Code<input required pattern="[a-z][a-z0-9_\-]{1,63}" value={code} onChange={(e) => setCode(e.target.value)} title="lowercase letters, digits, - and _" /></label>
      <label>Name<input required value={name} onChange={(e) => setName(e.target.value)} /></label>
      <label>Description<input value={description} onChange={(e) => setDescription(e.target.value)} /></label>
      <MappingEditor rows={rows} onChange={setRows} />
      <label className="check"><input type="checkbox" checked={keep} onChange={(e) => setKeep(e.target.checked)} />Keep unmapped fields</label>
      <div className="row"><button className="primary">Create template</button><button type="button" onClick={onCancel}>Cancel</button></div>
    </form>
  );
}

function Detail({ code, canEdit, guard, onChanged }: { code: string; canEdit: boolean; guard: (f: () => Promise<unknown>, ok?: string) => Promise<void>; onChanged: () => void }) {
  const d = useLoad(() => api<TemplateSummary>(`/mapping-templates/${code}`), [code]);
  const [rows, setRows] = useState<MapRow[] | null>(null);
  const [keep, setKeep] = useState(false);
  const [notes, setNotes] = useState("");
  const [sample, setSample] = useState('[{"id": "1", "name": "ann"}]');
  const [res, setRes] = useState<TestResult | null>(null);
  const [terr, setTerr] = useState<string | null>(null);
  const t = d.data;
  const last = t?.versions?.[t.versions.length - 1];
  const cur = rows ?? last?.mappings ?? [];
  const curKeep = rows ? keep : last?.keep_unmapped ?? false;
  const dirty = rows !== null;

  async function runTest() {
    setTerr(null); setRes(null);
    try { setRes(await api<TestResult>("/mapping-templates/test", { method: "POST", body: { mappings: cur, keep_unmapped: curKeep, rows: JSON.parse(sample) } })); }
    catch (x) { setTerr(x instanceof SyntaxError ? `Sample is not valid JSON: ${x.message}` : (x as Error).message); }
  }
  async function exportVersion(v: number) {
    const doc = await api(`/mapping-templates/${code}/versions/${v}/export`);
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify(doc, null, 2)], { type: "application/json" })); a.download = `${code}-v${v}.json`; a.click();
  }
  if (!t) return <p>Loading…</p>;
  return (
    <section className="card" aria-label={`Template ${code}`}>
      <div className="row"><h2>{t.name} <span className="mono small muted">{code}</span></h2><div className="grow" />
        {canEdit && (t.archived
          ? <button onClick={() => guard(() => api(`/mapping-templates/${code}/unarchive`, { method: "POST" }).then(onChanged).then(d.reload), "Restored.")}>Restore</button>
          : <button onClick={() => guard(() => api(`/mapping-templates/${code}/archive`, { method: "POST" }).then(d.reload), "Archived. Existing integrations are unaffected.")}>Archive</button>)}</div>
      {t.description && <p>{t.description}</p>}
      <p className="small muted">Expects input fields: <span className="mono">{t.requires_fields.join(", ") || "none"}</span></p>
      <h3>Mappings — {dirty ? "editing (unsaved)" : `v${t.latest_version}`}</h3>
      <MappingEditor rows={cur} disabled={!canEdit} onChange={(r) => { if (rows === null) setKeep(curKeep); setRows(r); }} />
      <label className="check"><input type="checkbox" checked={curKeep} disabled={!canEdit} onChange={(e) => { if (rows === null) setRows(cur); setKeep(e.target.checked); }} />Keep unmapped fields</label>
      {canEdit && dirty && (
        <div className="row"><label className="inline grow">What changed?<input value={notes} onChange={(e) => setNotes(e.target.value)} /></label>
          <button className="primary" onClick={() => guard(async () => { await api(`/mapping-templates/${code}/versions`, { method: "POST", body: { mappings: cur, keep_unmapped: curKeep, notes } }); setRows(null); setNotes(""); d.reload(); onChanged(); }, "Saved as a new version.")}>Save as new version</button>
          <button onClick={() => setRows(null)}>Discard changes</button></div>)}
      <h3>Try it</h3>
      <label>Sample input rows (JSON array)<textarea className="mono small" rows={4} value={sample} onChange={(e) => setSample(e.target.value)} /></label>
      <button onClick={runTest}>Run sample</button>
      <ErrorBanner error={terr} />
      {res && (<div role="region" aria-label="Sample result"><p className="small">{res.rows_in} in → {res.rows_out} out{res.rejected.length ? `, ${res.rejected.length} rejected` : ""}</p>
        <pre className="mono small">{JSON.stringify(res.output, null, 2)}</pre>
        {res.rejected.map((r, i) => <p key={i} className="err small">{r.message}</p>)}</div>)}
      <h3>Versions</h3>
      <ul className="small">{[...(t.versions ?? [])].reverse().map((v) => (
        <li key={v.version}><strong>v{v.version}</strong> · {fmtTime(v.created_at)} · {v.created_by}{v.notes && <> — {v.notes}</>}
          {v.diff && <span className="muted"> (+{v.diff.added.length} −{v.diff.removed.length} ~{v.diff.changed.length})</span>}{" "}
          <button onClick={() => exportVersion(v.version)}>Export</button></li>))}</ul>
      <h3>Used by</h3>
      {!t.usage?.length ? <p className="muted small">No integration uses this template yet.</p> : (
        <ul className="small">{t.usage.map((u, i) => (
          <li key={i}><Link to={`/integrations/${u.flow}`}>{u.flow}</Link> v{u.flow_version} ({u.flow_status.toLowerCase()}), step “{u.node}” — template v{u.template_version}
            {u.template_version < t.latest_version && <span className="badge warn"> behind: v{t.latest_version} available</span>}</li>))}</ul>)}
    </section>
  );
}

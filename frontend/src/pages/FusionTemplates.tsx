import { useState, type FormEvent } from "react";
import { ApiError, api, type FusionTemplateSummary } from "../api";
import { useAuth } from "../auth";
import { Empty, ErrorBanner, useLoad } from "../components/ui";
import { FBDI_SAMPLE, HDL_SAMPLE } from "../flowModel";

export function FusionTemplatesPage() {
  const { can } = useAuth();
  const list = useLoad(() => api<{ items: FusionTemplateSummary[] }>("/fusion/templates"), []);
  const [viewing, setViewing] = useState<{ title: string; json: string } | null>(null);
  const [text, setText] = useState("");
  const [creating, setCreating] = useState(false);
  const [problems, setProblems] = useState<string[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [ok, setOk] = useState<string | null>(null);

  async function open(t: FusionTemplateSummary, v: number) {
    try { setViewing({ title: `${t.code} v${v} (${t.kind.toUpperCase()}) — immutable`, json: JSON.stringify(await api(`/fusion/templates/${t.kind}/${t.code}/${v}`), null, 2) }); }
    catch (e) { setErr((e as Error).message); }
  }
  async function create(e: FormEvent) {
    e.preventDefault(); setErr(null); setProblems([]); setOk(null);
    let def: unknown;
    try { def = JSON.parse(text); } catch (x) { setErr(`Not valid JSON: ${(x as Error).message}`); return; }
    try {
      const r = await api<{ code: string; version: number }>("/fusion/templates", { method: "POST", body: { definition: def } });
      setOk(`Saved ${r.code} as version ${r.version}. Versions are immutable; reference it from a target as …@${r.version}.`); setCreating(false); setText(""); list.reload();
    } catch (x) { const a = x as ApiError; setErr(a.problems.length ? "The template has problems:" : a.message); setProblems(a.problems); }
  }
  return (
    <div className="page">
      <div className="row"><h1>Fusion templates</h1><div className="grow" />
        {can("flow.design") && <button className="primary" onClick={() => { setCreating(true); setText(JSON.stringify(FBDI_SAMPLE, null, 2)); }}>New template version</button>}</div>
      <p className="muted">An FBDI/HDL template describes the columns, types and limits of one Oracle import file set, plus where and how to import it. UDI does not ship Oracle's templates:
        define yours from the Oracle template you use. Saved versions can never change, and a flow must name an explicit version (<code>fbdi:AP_INVOICES@2</code>), so a published integration never changes behaviour silently.</p>
      <ErrorBanner error={err} />
      {problems.length > 0 && <ul className="err" role="alert">{problems.map((p, i) => <li key={i}>{p}</li>)}</ul>}
      {ok && <div className="banner ok" role="status">{ok}</div>}
      {creating && (
        <form className="card" onSubmit={create}>
          <h2>New template version</h2>
          <div className="row"><button type="button" onClick={() => setText(JSON.stringify(FBDI_SAMPLE, null, 2))}>FBDI example</button>
            <button type="button" onClick={() => setText(JSON.stringify(HDL_SAMPLE, null, 2))}>HDL example</button>
            <span className="muted small">If the code already exists, this becomes the next version.</span></div>
          <label>Definition (JSON)<textarea className="mono small" rows={18} spellCheck={false} value={text} onChange={(e) => setText(e.target.value)} /></label>
          <div className="row"><button className="primary">Validate and save</button><button type="button" onClick={() => setCreating(false)}>Cancel</button></div>
        </form>)}
      {list.loading && !list.data ? <p>Loading…</p> : !list.data?.items.length ? <Empty title="No templates yet">Create one to load data into Oracle Fusion.</Empty> : (
        <table><thead><tr><th>Type</th><th>Code</th><th>Versions</th></tr></thead>
          <tbody>{list.data.items.map((t) => (
            <tr key={`${t.kind}/${t.code}`}><td><span className="badge neutral">{t.kind.toUpperCase()}</span></td><td className="mono">{t.code}</td>
              <td className="row">{t.versions.map((v) => <button key={v} onClick={() => open(t, v)}>v{v}</button>)}</td></tr>))}</tbody></table>)}
      {viewing && <div className="card"><div className="row"><h3>{viewing.title}</h3><div className="grow" /><button onClick={() => setViewing(null)}>Close</button></div><pre className="mono small">{viewing.json}</pre></div>}
    </div>
  );
}

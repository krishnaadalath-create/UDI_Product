import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, type DeploymentRow, type DiffDetail, type FlowVersionInfo, type Preflight, type PromotionOverview, type PromotionPath } from "../api";
import { useAuth } from "../auth";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad } from "../components/ui";

const ICON = { pass: "✓", fail: "✗", warn: "⚠", info: "ℹ" } as const;
const CLS = { pass: "ok-text", fail: "err", warn: "warn-text", info: "muted" } as const;

export function DiffView({ d }: { d: DiffDetail }) {
  if (d.identical) return <p className="small" data-testid="diff">The two versions are identical.</p>;
  return (
    <div className="small" data-testid="diff">
      {!d.baseline && <p className="muted">Nothing is deployed there yet, so everything is new.</p>}
      {d.added.length > 0 && <p><strong>Added steps:</strong> {d.added.join(", ")}</p>}
      {d.removed.length > 0 && <p><strong>Removed steps:</strong> {d.removed.join(", ")}</p>}
      {d.changed.map((c) => (<div key={c.node}><strong>Changed step {c.node}</strong>{c.type_changed && " (type changed)"}
        <ul>{c.config.map((k) => <li key={k.key}><span className="mono">{k.key}</span>: <span className="mono muted">{k.from || "(unset)"}</span> → <span className="mono">{k.to || "(unset)"}</span></li>)}</ul></div>))}
      {d.edges_added.length > 0 && <p><strong>New links:</strong> {d.edges_added.map((e) => `${e.source}→${e.target}`).join(", ")}</p>}
      {d.edges_removed.length > 0 && <p><strong>Removed links:</strong> {d.edges_removed.map((e) => `${e.source}→${e.target}`).join(", ")}</p>}
      {d.settings.map((s) => <p key={s.key}><strong>{s.key}</strong>: {s.from || "(unset)"} → {s.to || "(unset)"}</p>)}
    </div>
  );
}

export function PromotionPage() {
  const { can } = useAuth();
  const ov = useLoad(() => api<PromotionOverview>("/promotions/overview"), []);
  const path = useLoad(() => api<PromotionPath>("/promotion-path"), []);
  const [flow, setFlow] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  return (
    <div className="page">
      <div className="row"><h1>Promotion</h1><div className="grow" /><button onClick={() => { ov.reload(); path.reload(); }}>Refresh</button></div>
      <p className="muted">Move an exact, published version from one environment to the next. Each move is checked first, recorded in the history, and never changes a connection's configuration.</p>
      <ErrorBanner error={err ?? ov.error ?? path.error} />
      {ov.loading && !ov.data ? <p>Loading…</p> : !ov.data?.items.length ? <Empty title="No integrations yet">Create and publish an integration first.</Empty> : (
        <table data-testid="matrix"><thead><tr><th>Integration</th>{ov.data.stages.map((s) => <th key={s}>{s}</th>)}<th>Latest published</th></tr></thead>
          <tbody>{ov.data.items.map((i) => (
            <tr key={i.flow} className={`clickable ${flow === i.flow ? "sel" : ""}`} tabIndex={0} onClick={() => setFlow(i.flow)} onKeyDown={(e) => { if (e.key === "Enter") setFlow(i.flow); }}>
              <td><strong>{i.flow}</strong></td>
              {ov.data!.stages.map((s) => { const c = i.cells[s]; const pend = i.pending.find((p) => p.to === s);
                return <td key={s} data-testid={`cell-${i.flow}-${s}`}>{c ? <>v{c.version}{c.rollback && <span className="badge warn" title="a rollback">rollback</span>}</> : <span className="muted">—</span>}
                  {pend && <div className="small warn-text">▲ v{pend.version} waiting here</div>}</td>; })}
              <td>{i.latest_published ? `v${i.latest_published}` : <span className="muted">none</span>}</td></tr>))}</tbody></table>)}
      {flow && ov.data && <FlowPanel key={flow} flow={flow} stages={ov.data.stages} canDeploy={can("flow.deploy")} onChanged={() => ov.reload()} setErr={setErr} />}
      {path.data && <PathEditor p={path.data} reload={() => { path.reload(); ov.reload(); }} setErr={setErr} />}
    </div>
  );
}

function FlowPanel({ flow, stages, canDeploy, onChanged, setErr }: { flow: string; stages: string[]; canDeploy: boolean; onChanged: () => void; setErr: (s: string | null) => void }) {
  const vers = useLoad(() => api<{ items: FlowVersionInfo[] }>(`/flows/${flow}/versions`), [flow]);
  const hist = useLoad(() => api<{ items: DeploymentRow[] }>(`/flows/${flow}/deployments`), [flow]);
  const published = (vers.data?.items ?? []).filter((v) => v.status === "PUBLISHED");
  const [ver, setVer] = useState<number | null>(null);
  const [env, setEnv] = useState<string>("");
  const [pf, setPf] = useState<Preflight | null>(null);
  const [pfErr, setPfErr] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [done, setDone] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [tick, setTick] = useState(0);
  const [cmp, setCmp] = useState<{ a: number; b: number } | null>(null);
  const [diff, setDiff] = useState<DiffDetail | null>(null);

  useEffect(() => { if (ver === null && published.length) setVer(published[published.length - 1].version); }, [published.length]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { if (!env && stages.length) setEnv(stages[Math.min(1, stages.length - 1)]); }, [stages.join("|")]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { setDone(null); }, [ver, env]);  // a success message belongs to the move just made; changing the selection dismisses it
  useEffect(() => {
    setPf(null); setPfErr(null);
    if (!ver || !env || !canDeploy) return;
    let live = true;
    api<Preflight>(`/flows/${flow}/promotion?version=${ver}&environment=${env}`).then((r) => live && setPf(r)).catch((e: Error) => live && setPfErr(e.message));
    return () => { live = false; };
  }, [flow, ver, env, canDeploy, hist.data?.items.length, tick]);

  async function go() {
    setBusy(true); setErr(null); setDone(null);
    try {
      const r = await api<{ rollback: boolean; version: number; environment: string }>(`/flows/${flow}/versions/${ver}/promote`, { method: "POST", body: { environment: env, note } });
      setDone(`${r.rollback ? "Rolled back to" : "Promoted"} v${r.version} in ${r.environment}.`); setNote(""); hist.reload(); onChanged();
    } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  async function compare() {
    if (!cmp) return; setDiff(null);
    try { setDiff(await api<DiffDetail>(`/flows/${flow}/compare?from_version=${cmp.a}&to_version=${cmp.b}`)); } catch (e) { setErr((e as Error).message); }
  }

  return (
    <section className="card" aria-label={`Promote ${flow}`}>
      <div className="row"><h2>{flow}</h2><div className="grow" /><Link to={`/integrations/${flow}`}>Open in designer</Link></div>
      {!published.length ? <Empty title="Nothing published">Publish a version in the designer to promote it.</Empty> : (<>
        <div className="row">
          <label>Version<select value={ver ?? ""} onChange={(e) => setVer(+e.target.value)}>{published.map((v) => <option key={v.version} value={v.version}>v{v.version}</option>)}</select></label>
          <label>Into<select value={env} onChange={(e) => setEnv(e.target.value)}>{stages.map((s) => <option key={s}>{s}</option>)}</select></label>
        </div>
        {!canDeploy ? <p className="muted">Your roles do not allow promoting.</p> : pfErr ? <div className="banner bad" role="alert">{pfErr}</div> : !pf ? <p className="muted">Checking…</p> : (<div data-testid="preflight">
          <div className="row"><h3>Readiness for {env}</h3><button type="button" onClick={() => setTick((t) => t + 1)}>Re-check</button></div>
          {pf.rollback && <span className="badge warn" data-testid="rb-badge">rollback of v{pf.active_version}</span>}
          <ul className="checks">{pf.checks.map((c) => (
            <li key={c.key} data-testid={`chk-${c.key}`} data-status={c.status}><span className={CLS[c.status]} aria-label={c.status}>{ICON[c.status]}</span> <strong>{c.title}.</strong> {c.message}</li>))}</ul>
          <details open={pf.changes.baseline}><summary>What changes in {env}{pf.active_version ? ` (v${pf.active_version} → v${pf.version})` : ""}</summary><DiffView d={pf.changes} /></details>
          {pf.rollback && <label className="inline">Why roll back? (required)<input value={note} onChange={(e) => setNote(e.target.value)} placeholder="e.g. v3 broke the name column" /></label>}
          {!pf.rollback && <label className="inline">Note (optional)<input value={note} onChange={(e) => setNote(e.target.value)} /></label>}
          <div className="row"><button className="primary" disabled={busy || !pf.can_promote || (pf.rollback && note.trim().length < 3)} onClick={go}>
            {pf.rollback ? "Roll back" : "Promote"} v{pf.version} to {env}</button>
            {!pf.can_promote && <span className="err small">Blocked: {pf.blockers.join(", ")}</span>}</div>
        </div>)}
        {done && <div className="banner ok" role="status" data-testid="promoted">{done}</div>}
        <h3>Compare versions</h3>
        <div className="row"><label>Compare from<select aria-label="Compare from" value={cmp?.a ?? ""} onChange={(e) => setCmp({ a: +e.target.value, b: cmp?.b ?? +e.target.value })}><option value="" disabled>—</option>{published.map((v) => <option key={v.version} value={v.version}>v{v.version}</option>)}</select></label>
          <label>Compare to<select aria-label="Compare to" value={cmp?.b ?? ""} onChange={(e) => setCmp({ a: cmp?.a ?? +e.target.value, b: +e.target.value })}><option value="" disabled>—</option>{published.map((v) => <option key={v.version} value={v.version}>v{v.version}</option>)}</select></label>
          <button disabled={!cmp} onClick={compare}>Compare</button></div>
        {diff && <DiffView d={diff} />}
      </>)}
      <h3>Deployment history</h3>
      {!hist.data?.items.length ? <p className="muted">Nothing deployed yet.</p> : (
        <table data-testid="history"><thead><tr><th>When</th><th>Version</th><th>Environment</th><th>How</th><th>By</th><th>Note</th></tr></thead>
          <tbody>{hist.data.items.map((h) => (
            <tr key={h.id}><td>{fmtTime(h.deployed_at)}</td><td>v{h.version} {h.active && <StatusBadge status="ACTIVE" />}</td><td>{h.environment}</td>
              <td>{h.rollback ? "rollback" : h.via === "promote" ? `promoted from ${h.from_environment ?? "—"}` : "deployed"}{h.approval_request && " (approved)"}</td><td>{h.deployed_by}</td><td>{h.note}</td></tr>))}</tbody></table>)}
    </section>
  );
}

function PathEditor({ p, reload, setErr }: { p: PromotionPath; reload: () => void; setErr: (s: string | null) => void }) {
  const [stages, setStages] = useState(p.stages);
  const [req, setReq] = useState(p.require_successful_run);
  useEffect(() => { setStages(p.stages); setReq(p.require_successful_run); }, [p.stages.join("|"), p.require_successful_run]); // eslint-disable-line react-hooks/exhaustive-deps
  const free = p.environments.filter((e) => !stages.includes(e));
  const move = (i: number, d: number) => { const n = [...stages]; [n[i], n[i + d]] = [n[i + d], n[i]]; setStages(n); };
  async function save() {
    setErr(null);
    try { await api("/promotion-path", { method: "PUT", body: { stages, require_successful_run: req } }); reload(); } catch (e) { setErr((e as Error).message); }
  }
  async function reset() {
    if (!window.confirm("Reset to the default order DEV → TEST → PROD?")) return;
    setErr(null);
    try { await api("/promotion-path", { method: "DELETE" }); reload(); } catch (e) { setErr((e as Error).message); }
  }
  return (
    <section>
      <h2>Promotion path</h2>
      <p className="small muted">A version can only enter a stage after it was deployed to the stage before it. {p.configured ? "This organisation has its own path." : "Using the default path."}</p>
      <ol data-testid="path">{stages.map((s, i) => (
        <li key={s}>{s}{p.can_manage && <> <button type="button" aria-label={`Move ${s} earlier`} disabled={i === 0} onClick={() => move(i, -1)}>↑</button>
          <button type="button" aria-label={`Move ${s} later`} disabled={i === stages.length - 1} onClick={() => move(i, 1)}>↓</button>
          <button type="button" aria-label={`Remove ${s} from the path`} onClick={() => setStages(stages.filter((x) => x !== s))}>Remove</button></>}</li>))}</ol>
      {p.can_manage ? (<>
        {free.length > 0 && <label className="inline">Add stage<select value="" onChange={(e) => e.target.value && setStages([...stages, e.target.value])}><option value="">—</option>{free.map((e) => <option key={e}>{e}</option>)}</select></label>}
        <label className="check"><input type="checkbox" checked={req} onChange={(e) => setReq(e.target.checked)} />Require a successful run in the previous stage before promoting</label>
        <div className="row"><button className="primary" disabled={stages.length < 2} onClick={save}>Save path</button>{p.configured && <button onClick={reset}>Reset to default</button>}</div>
      </>) : <p className="small muted">Only an administrator can change the path.</p>}
      {p.require_successful_run && !p.can_manage && <p className="small">A successful run in the previous stage is required.</p>}
    </section>
  );
}

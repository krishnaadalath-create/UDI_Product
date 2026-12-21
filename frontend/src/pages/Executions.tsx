import { Fragment, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, type ExecutionDetail, type ExecutionSummary, type RecordError } from "../api";
import { useAuth } from "../auth";
import { FusionPanel } from "../components/FusionPanel";
import { ACTIVE_STATES, Empty, ErrorBanner, StatusBadge, fmtTime, useLoad, usePoll } from "../components/ui";

const TERMINAL = ["SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED"];

export function ExecutionsPage() {
  const { data, error, loading, reload } = useLoad(() => api<{ items: ExecutionSummary[] }>("/executions?limit=100"), []);
  usePoll(!!data?.items.some((x) => !TERMINAL.includes(x.status) && x.status !== "PAUSED"), reload, 2000);
  return (
    <div className="page">
      <div className="row"><h1>Executions</h1><div className="grow" /><button onClick={reload}>Refresh</button></div>
      <ErrorBanner error={error} />
      {loading && !data ? <p>Loading…</p> : !data?.items.length ? <Empty title="No executions yet">Run a deployed integration from its designer.</Empty> : (
        <table><thead><tr><th>Started</th><th>Integration</th><th>Version</th><th>Environment</th><th>Runs on</th><th>Status</th><th>Finished</th></tr></thead>
          <tbody>{data.items.map((x) => (
            <tr key={x.id}><td><Link to={`/executions/${x.id}`}>{fmtTime(x.started_at)}</Link></td><td>{x.flow}</td><td>v{x.version}</td>
              <td>{x.environment}</td><td>{x.agent ? <span title="the engine ran inside your network">agent {x.agent}</span> : <span className="muted">UDI workers</span>}</td><td><StatusBadge status={x.status} /></td><td>{fmtTime(x.finished_at)}</td></tr>))}</tbody></table>)}
    </div>
  );
}

export function ExecutionDetailPage() {
  const { id } = useParams();
  const { can } = useAuth();
  const run = useLoad(() => api<ExecutionDetail>(`/executions/${id}`), [id]);
  const errs = useLoad(() => api<{ items: RecordError[]; payload_masked: boolean; on_agent?: boolean }>(`/executions/${id}/errors`), [id]);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [open, setOpen] = useState<number | null>(null);

  const d = run.data;
  const live = !!d && (ACTIVE_STATES.includes(d.status) || d.pause_requested || d.cancel_requested);
  usePoll(live, () => { run.reload(); errs.reload(); });

  async function act(path: string, body?: unknown) {
    setBusy(true); setMsg(null);
    try { await api(`/executions/${id}/${path}`, { method: "POST", body: body ?? {} }); run.reload(); errs.reload(); }
    catch (e) { setMsg((e as Error).message); } finally { setBusy(false); }
  }

  const canControl = d ? can("flow.execute", d.environment) : false;
  const finished = !!d && TERMINAL.includes(d.status);
  const written = d ? Object.values(d.targets).reduce((n, t) => n + t.records_written, 0) : 0;
  const retryable = (s: string) => finished && ["FAILED", "SKIPPED", "CANCELLED"].includes(s);

  return (
    <div className="page">
      <p><Link to="/executions">← Executions</Link></p>
      <ErrorBanner error={run.error ?? msg} />
      {run.loading && !d ? <p>Loading…</p> : d && (<>
        <div className="row">
          <h1>{d.flow} <small>v{d.version}</small></h1><StatusBadge status={d.status} /><span className="badge neutral">{d.environment}</span>
          {d.agent && <span className="badge run" data-testid="on-agent" title="the engine ran inside your network">ran on agent {d.agent.name}</span>}
          {live && <span className="muted small" aria-live="polite">{written.toLocaleString()} records written · updating…</span>}
          <div className="grow" />
          {canControl && (<>
            {["QUEUED", "RUNNING"].includes(d.status) && !d.pause_requested && !d.cancel_requested &&
              <button disabled={busy} onClick={() => act("pause")}>Pause</button>}
            {d.pause_requested && <span className="muted small">Pausing after the current chunk…</span>}
            {d.status === "PAUSED" && <button className="primary" disabled={busy} onClick={() => act("resume")}>Resume</button>}
            {!finished && !d.cancel_requested && <button className="danger-outline" disabled={busy}
              onClick={() => { if (window.confirm("Cancel this execution? Records already written are kept.")) act("cancel"); }}>Cancel</button>}
            {d.cancel_requested && <span className="muted small">Cancelling after the current chunk…</span>}
            {finished && Object.values(d.targets).some((t) => t.status !== "SUCCEEDED") &&
              <button disabled={busy} onClick={() => act("retry")}>Retry unfinished targets</button>}
          </>)}
        </div>
        {d.error && <div className="banner bad" role="alert">{d.error}</div>}
        <p className="muted small">Started {fmtTime(d.started_at)}{d.finished_at ? ` · finished ${fmtTime(d.finished_at)}` : ""}</p>
        <h2>Targets</h2>
        <p className="muted small">Each target is tracked and retried independently; successful targets are never rewritten.</p>
        <table><thead><tr><th>Target</th><th>Status</th><th>Written</th><th>Rejected</th><th>Attempts</th><th>Error</th><th /></tr></thead>
          <tbody>{Object.entries(d.targets).map(([t, v]) => (
            <tr key={t}><td className="mono">{t}</td><td><StatusBadge status={v.status} /></td><td>{v.records_written.toLocaleString()}</td><td>{v.records_failed}</td>
              <td>{v.attempts}</td><td className="small">{v.error ?? ""}</td>
              <td>{canControl && retryable(v.status) && <button disabled={busy} onClick={() => act("retry", { targets: [t] })}>Retry this target</button>}</td></tr>))}</tbody></table>
        <FusionPanel runId={d.id} canDownload={can("execution.view_payload", d.environment)} live={live} />
        <h2>Record errors</h2>
        {errs.error && <ErrorBanner error={errs.error} />}
        {errs.data?.payload_masked && !errs.data?.on_agent && <p className="muted small">Record values are masked for your role.</p>}
        {errs.data?.on_agent && <p className="muted small" data-testid="agent-errors-note">This execution ran on a Secure Agent. UDI keeps only the number of rejected records per step; the records themselves and their details stay on the agent.</p>}
        {!errs.data?.items.length ? <Empty title="No record errors" /> : (
          <table><thead><tr><th>Target</th><th>Node</th><th>Record</th><th>Field</th><th>Severity</th><th>Code</th><th>Message</th><th /></tr></thead>
            <tbody>{errs.data.items.map((e, i) => (<Fragment key={i}>
              <tr><td className="mono">{e.target_id}</td><td className="mono">{e.node_id}</td><td>{e.record_key}</td><td>{e.field ?? "—"}</td>
                <td><span className={`badge ${e.severity === "error" ? "bad" : "warn"}`}>{e.severity}</span></td><td>{e.code}</td><td>{e.message}</td>
                <td><button onClick={() => setOpen(open === i ? null : i)} aria-expanded={open === i}>{open === i ? "Hide" : "Payload"}</button></td></tr>
              {open === i && <tr><td colSpan={8}><pre className="mono small">{JSON.stringify(e.payload, null, 2)}</pre></td></tr>}</Fragment>))}</tbody></table>)}
      </>)}
    </div>
  );
}

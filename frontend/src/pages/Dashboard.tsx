import { useState } from "react";
import { Link } from "react-router-dom";
import { api, type DashboardData } from "../api";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad, usePoll } from "../components/ui";

const WINDOWS = [{ h: 1, label: "Last hour" }, { h: 24, label: "Last 24 hours" }, { h: 168, label: "Last 7 days" }, { h: 720, label: "Last 30 days" }];

const pct = (r: number | null) => (r === null ? "—" : `${(r * 100).toFixed(r === 1 || r === 0 ? 0 : 1)}%`);
const dur = (s: number | null) => (s === null ? "—" : s < 60 ? `${s.toFixed(s < 10 ? 1 : 0)}s` : `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`);
const ago = (s: number) => (s < 90 ? `${s}s` : s < 5400 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`);

function Stat({ label, value, sub, tone, testid }: { label: string; value: string | number; sub?: string; tone?: "bad" | "ok"; testid: string }) {
  return (
    <div className="card stat" data-testid={testid}>
      <div className="muted small">{label}</div>
      <strong className={tone === "bad" ? "err" : tone === "ok" ? "ok-text" : ""}>{value}</strong>
      {sub && <div className="muted small">{sub}</div>}
    </div>
  );
}

/** Stacked bars, one per bucket. Plain SVG; each bar carries its numbers as a <title> and the chart has a text summary. */
function RunsChart({ series, bucket }: { series: DashboardData["runs"]["series"]; bucket: "hour" | "day" }) {
  const W = 720, H = 140, pad = 22;
  const max = Math.max(1, ...series.map((b) => b.succeeded + b.failed + b.other));
  const bw = (W - pad) / Math.max(1, series.length);
  const label = (iso: string) => { const d = new Date(iso + "Z"); return bucket === "hour" ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : d.toLocaleDateString([], { month: "short", day: "numeric" }); };
  const total = series.reduce((n, b) => n + b.succeeded + b.failed + b.other, 0);
  return (
    <svg viewBox={`0 0 ${W} ${H + 18}`} role="img" aria-label={`Runs per ${bucket}: ${total} in total`} className="runs-chart" data-testid="runs-chart">
      <line x1={pad} x2={W} y1={H} y2={H} stroke="var(--line)" />
      <text x={0} y={12} className="small" fill="var(--muted)">{max}</text>
      {series.map((b, i) => {
        const x = pad + i * bw, w = Math.max(1, bw - 2);
        const hs = (n: number) => (n / max) * (H - 16);
        const hOk = hs(b.succeeded), hBad = hs(b.failed), hOther = hs(b.other);
        return (
          <g key={b.start} data-bucket={b.start}>
            <title>{`${label(b.start)}: ${b.succeeded} succeeded, ${b.failed} failed or partial, ${b.other} other`}</title>
            <rect x={x} width={w} y={H - hOk} height={hOk} fill="var(--ok)" />
            <rect x={x} width={w} y={H - hOk - hBad} height={hBad} fill="var(--bad)" />
            <rect x={x} width={w} y={H - hOk - hBad - hOther} height={hOther} fill="var(--muted)" opacity={0.5} />
            {(i === 0 || i === series.length - 1 || i === Math.floor(series.length / 2)) &&
              <text x={x} y={H + 14} className="small" fill="var(--muted)">{label(b.start)}</text>}
          </g>
        );
      })}
    </svg>
  );
}

export function DashboardPage() {
  const [hours, setHours] = useState(24);
  const [env, setEnv] = useState("");
  const { data, error, loading, reload } = useLoad(() => api<DashboardData>(`/dashboard?hours=${hours}${env ? `&environment=${env}` : ""}`), [hours, env]);
  usePoll(true, reload, 10000);

  const attention: { key: string; text: string; to?: string }[] = [];
  if (data) {
    const r = data.runs;
    const failed = (r.by_status.FAILED ?? 0) + (r.by_status.PARTIAL_SUCCESS ?? 0);
    if (failed) attention.push({ key: "fails", text: `${failed} run${failed > 1 ? "s" : ""} failed or only partly succeeded in this period`, to: "/executions" });
    if (data.workers && data.workers.queue_ready > 0 && data.workers.alive === 0) attention.push({ key: "noworker", text: `${data.workers.queue_ready} job(s) are waiting and no worker is alive`, to: "/workers" });
    if (r.active.queued > 0 && r.active.oldest_seconds > 300 && !(data.workers && data.workers.alive > 0)) attention.push({ key: "stuck", text: `A run has been waiting or active for ${ago(r.active.oldest_seconds)}`, to: "/executions" });
    if (data.agents?.offline) attention.push({ key: "agents", text: `${data.agents.offline} Secure Agent(s) offline: ${data.agents.offline_names.join(", ")}`, to: "/agents" });
    if (data.schedules.overdue) attention.push({ key: "overdue", text: `${data.schedules.overdue} schedule(s) are overdue — is the scheduler running?`, to: "/schedules" });
    if (data.schedules.missed) attention.push({ key: "missed", text: `${data.schedules.missed} scheduled run(s) were missed`, to: "/schedules" });
    if (data.schedules.failed) attention.push({ key: "schedfail", text: `${data.schedules.failed} scheduled run(s) ended in failure`, to: "/schedules" });
    if (data.approvals?.awaiting_me) attention.push({ key: "appr", text: `${data.approvals.awaiting_me} approval(s) waiting for your decision`, to: "/approvals" });
    if (data.notifications?.failed) attention.push({ key: "notif", text: `${data.notifications.failed} notification(s) could not be delivered`, to: "/notifications" });
    if (r.truncated) attention.push({ key: "trunc", text: "Too many runs in this window — only the newest 5,000 were counted. Choose a shorter period." });
  }

  return (
    <div className="page">
      <div className="row">
        <h1>Dashboard</h1><div className="grow" />
        <label>Period <select aria-label="Period" value={hours} onChange={(e) => setHours(+e.target.value)}>{WINDOWS.map((w) => <option key={w.h} value={w.h}>{w.label}</option>)}</select></label>
        <label>Environment <select aria-label="Environment" value={env} onChange={(e) => setEnv(e.target.value)}>
          <option value="">All you can see</option>{["DEV", "TEST", "PROD"].map((c) => <option key={c} value={c}>{c}</option>)}</select></label>
        <button onClick={reload}>Refresh</button>
      </div>
      <ErrorBanner error={error} />
      {loading && !data ? <p>Loading…</p> : data && (<>
        <div className="muted small">Counts runs started since {fmtTime(data.since)} in {data.environments.length ? data.environments.join(", ") : "no environments you can read"}. Refreshes every 10 s.</div>
        {!data.environments.length && <Empty title="No environments visible">Your roles do not include execution access to any environment.</Empty>}
        <div className="row" style={{ flexWrap: "wrap" }}>
          <Stat testid="stat-runs" label="Runs" value={data.runs.total} sub={`${data.runs.by_status.SUCCEEDED ?? 0} succeeded`} />
          <Stat testid="stat-rate" label="Success rate" value={pct(data.runs.success_rate)} tone={data.runs.success_rate === null ? undefined : data.runs.success_rate >= 0.95 ? "ok" : "bad"}
            sub={data.runs.success_rate === null ? "no finished runs" : "succeeded ÷ (succeeded + failed + partial)"} />
          <Stat testid="stat-active" label="Active now" value={data.runs.active.count} sub={`${data.runs.active.running} running · ${data.runs.active.queued} queued · ${data.runs.active.paused} paused`} />
          <Stat testid="stat-records" label="Records written" value={data.runs.records.written.toLocaleString()} sub={`${data.runs.records.failed.toLocaleString()} rejected`} />
          <Stat testid="stat-duration" label="Typical duration" value={dur(data.runs.duration_seconds.avg)} sub={data.runs.duration_seconds.samples ? `p95 ${dur(data.runs.duration_seconds.p95)} · ${data.runs.duration_seconds.samples} successful runs` : "no successful runs"} />
        </div>

        <h2>Needs attention</h2>
        {attention.length ? (
          <ul className="attention" data-testid="attention">{attention.map((a) => <li key={a.key} data-testid={`att-${a.key}`}>{a.to ? <Link to={a.to}>{a.text}</Link> : a.text}</li>)}</ul>
        ) : <div className="banner ok" data-testid="all-clear">Nothing needs attention in this period.</div>}

        <h2>Runs over time</h2>
        {data.runs.total ? <><RunsChart series={data.runs.series} bucket={data.runs.bucket} />
          <div className="muted small"><span className="chip" style={{ borderLeft: "10px solid var(--ok)" }}>succeeded</span><span className="chip" style={{ borderLeft: "10px solid var(--bad)" }}>failed or partial</span><span className="chip">other (running, queued, cancelled)</span> per {data.runs.bucket}, UTC buckets shown in your local time</div></>
          : <Empty title="No runs in this period">Run a deployed integration, or pick a longer period.</Empty>}

        <div className="row" style={{ alignItems: "flex-start", gap: 24, flexWrap: "wrap" }}>
          <div className="grow" style={{ minWidth: 340 }}>
            <h2>Integrations failing most</h2>
            {!data.runs.worst_flows.length ? <p className="muted">No failures in this period.</p> : (
              <table data-testid="worst"><thead><tr><th>Integration</th><th>Env</th><th>Failed / runs</th><th>Last failure</th></tr></thead>
                <tbody>{data.runs.worst_flows.map((w) => <tr key={`${w.flow}${w.environment}`}><td><Link to={`/executions/${w.last_run_id}`}>{w.flow}</Link></td><td>{w.environment}</td><td>{w.failures} / {w.runs}</td><td>{fmtTime(w.last_failure_at)}</td></tr>)}</tbody></table>)}
          </div>
          <div className="grow" style={{ minWidth: 340 }}>
            <h2>Recent failures</h2>
            {!data.runs.recent_failures.length ? <p className="muted">None.</p> : (
              <table data-testid="recent"><thead><tr><th>When</th><th>Integration</th><th>Status</th><th>Error</th></tr></thead>
                <tbody>{data.runs.recent_failures.map((f) => <tr key={f.id}><td><Link to={`/executions/${f.id}`}>{fmtTime(f.at)}</Link></td><td>{f.flow} v{f.version} · {f.environment}</td><td><StatusBadge status={f.status} /></td><td className="small">{f.error || "—"}</td></tr>)}</tbody></table>)}
          </div>
        </div>

        <div className="row" style={{ alignItems: "flex-start", gap: 24, flexWrap: "wrap" }}>
          <div className="grow" style={{ minWidth: 340 }}>
            <h2>Schedules</h2>
            <div className="muted small" data-testid="sched-sum">{data.schedules.enabled} enabled · {data.schedules.disabled} disabled</div>
            {!data.schedules.next.length ? <p className="muted">Nothing scheduled.</p> : (
              <table><thead><tr><th>Next run</th><th>Schedule</th><th>Integration</th><th>Env</th></tr></thead>
                <tbody>{data.schedules.next.map((s) => <tr key={s.id}><td>{fmtTime(s.next_run_at)}</td><td>{s.name}</td><td>{s.flow}</td><td>{s.environment}</td></tr>)}</tbody></table>)}
          </div>
          <div style={{ minWidth: 260 }}>
            <h2>Platform</h2>
            <table data-testid="platform"><tbody>
              {data.approvals && <tr><td>Approvals pending</td><td>{data.approvals.pending}{data.approvals.awaiting_me ? ` (${data.approvals.awaiting_me} for you)` : ""}</td></tr>}
              {data.workers && <tr><td>Workers alive</td><td>{data.workers.alive} / {data.workers.registered} · queue {data.workers.queue_ready}</td></tr>}
              {data.agents && <tr><td>Secure Agents online</td><td>{data.agents.online} / {data.agents.active}</td></tr>}
              {data.notifications && <tr><td>Notifications</td><td>{data.notifications.sent} sent · {data.notifications.failed} failed · {data.notifications.pending} pending</td></tr>}
            </tbody></table>
            <div className="muted small">Rows appear only for areas your roles can administer.</div>
          </div>
        </div>
      </>)}
    </div>
  );
}

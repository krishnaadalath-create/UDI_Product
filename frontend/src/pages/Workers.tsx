import { useState } from "react";
import { api, type StorageCheck, type StorageInfo, type WorkersInfo } from "../api";
import { Empty, ErrorBanner, useLoad, usePoll } from "../components/ui";

function StorageCard() {
  const info = useLoad(() => api<StorageInfo>("/system/storage"), []);
  const [res, setRes] = useState<StorageCheck | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  async function run() {
    setBusy(true); setErr(null); setRes(null);
    try { setRes(await api<StorageCheck>("/system/storage/check", { method: "POST" })); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  const d = info.data;
  return (
    <section className="card" aria-label="Artifact storage" data-testid="storage-card">
      <div className="row"><h2>Artifact storage</h2><div className="grow" /><button onClick={run} disabled={busy || !d}>{busy ? "Checking…" : "Run storage check"}</button></div>
      <ErrorBanner error={info.error ?? err} />
      {d && (<table className="small"><tbody>
        <tr><th>Backend</th><td data-testid="storage-backend">{d.backend === "s3" ? "S3-compatible object store" : "Local directory"}</td></tr>
        {d.backend === "s3" ? (<>
          <tr><th>Bucket</th><td className="mono">{d.bucket}{d.prefix ? ` / ${d.prefix}` : ""}</td></tr>
          <tr><th>Endpoint</th><td className="mono">{d.endpoint} ({d.region}){d.tls === false && <span className="badge warn" style={{ marginLeft: 6 }}>no TLS</span>}</td></tr>
        </>) : <tr><th>Directory</th><td className="mono">{d.directory}</td></tr>}
        <tr><th>Encryption at rest</th><td>{d.encryption}</td></tr>
        {d.shared_volume_required_for_multiple_nodes && <tr><th>Note</th><td>With more than one server this directory must be a shared volume, or use an object store.</td></tr>}
      </tbody></table>)}
      {res && (<div className={`banner ${res.ok ? "ok" : "bad"}`} role="status" data-testid="storage-result">
        {res.ok ? `Storage is healthy (${res.latency_ms} ms): ${res.steps.join(", ")}.` : `Storage check failed after: ${res.steps.join(", ") || "nothing"}. ${res.error ?? ""}`}</div>)}
    </section>
  );
}

export function WorkersPage() {
  const { data, error, loading, reload } = useLoad(() => api<WorkersInfo>("/system/workers"), []);
  usePoll(true, reload, 3000);
  return (
    <div className="page">
      <div className="row"><h1>Workers &amp; queue</h1><div className="grow" /><button onClick={reload}>Refresh</button></div>
      <ErrorBanner error={error} />
      <StorageCard />
      {loading && !data ? <p>Loading…</p> : data && (<>
        <div className="row">
          <div className="card stat"><div className="muted small">Waiting in queue</div><strong>{data.queue.ready}</strong></div>
          <div className="card stat"><div className="muted small">Being processed</div><strong>{data.queue.in_flight}</strong></div>
          <div className="card stat"><div className="muted small">Workers alive</div><strong>{data.workers.filter((w) => w.alive).length} / {data.workers.length}</strong></div>
        </div>
        {data.queue.ready > 0 && !data.workers.some((w) => w.alive) &&
          <div className="banner bad" role="alert">Jobs are waiting but no worker is alive. Start one with <code>python -m udi.worker</code>.</div>}
        {!data.workers.length ? <Empty title="No workers have registered">Executions stay QUEUED until a worker runs.</Empty> : (
          <table><thead><tr><th>Worker</th><th>Host</th><th>PID</th><th>State</th><th>Current run</th><th>Jobs done</th><th>Last seen</th></tr></thead>
            <tbody>{data.workers.map((w) => (
              <tr key={w.id}><td className="mono small">{w.id}</td><td>{w.host}</td><td>{w.pid}</td>
                <td><span className={`badge ${w.alive ? "ok" : "bad"}`}>{w.alive ? (w.current_run ? "busy" : "idle") : "offline"}</span></td>
                <td className="mono small">{w.current_run ?? "—"}</td><td>{w.jobs_done}</td><td>{w.last_seen_seconds_ago}s ago</td></tr>))}</tbody></table>)}
      </>)}
    </div>
  );
}

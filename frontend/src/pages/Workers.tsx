import { api, type WorkersInfo } from "../api";
import { Empty, ErrorBanner, useLoad, usePoll } from "../components/ui";

export function WorkersPage() {
  const { data, error, loading, reload } = useLoad(() => api<WorkersInfo>("/system/workers"), []);
  usePoll(true, reload, 3000);
  return (
    <div className="page">
      <div className="row"><h1>Workers &amp; queue</h1><div className="grow" /><button onClick={reload}>Refresh</button></div>
      <ErrorBanner error={error} />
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

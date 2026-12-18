import { api, type AuditItem } from "../api";
import { Empty, ErrorBanner, fmtTime, useLoad } from "../components/ui";

export function AuditPage() {
  const { data, error, loading, reload } = useLoad(() => api<{ items: AuditItem[] }>("/audit?limit=200"), []);
  return (
    <div className="page">
      <div className="row"><h1>Audit log</h1><div className="grow" /><button onClick={reload}>Refresh</button></div>
      <ErrorBanner error={error} />
      {loading ? <p>Loading…</p> : !data?.items.length ? <Empty title="No audit events" /> : (
        <table><thead><tr><th>Time</th><th>Action</th><th>Entity</th><th>Env</th><th>Detail</th></tr></thead>
          <tbody>{data.items.map((a, i) => (
            <tr key={i}><td>{fmtTime(a.at)}</td><td>{a.action}</td><td>{a.entity} {a.entity_id}</td><td>{a.environment ?? "—"}</td>
              <td className="mono small">{JSON.stringify(a.detail)}</td></tr>))}</tbody></table>
      )}
    </div>
  );
}

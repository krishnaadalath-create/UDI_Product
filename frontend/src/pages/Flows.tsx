import { useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, type FlowSummary } from "../api";
import { useAuth } from "../auth";
import { Empty, ErrorBanner, StatusBadge, useLoad } from "../components/ui";

export function FlowsPage() {
  const { can } = useAuth();
  const nav = useNavigate();
  const { data, error, loading } = useLoad(() => api<{ items: FlowSummary[] }>("/flows"), []);
  const [creating, setCreating] = useState(false);
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [err, setErr] = useState<string | null>(null);

  async function create(e: FormEvent) {
    e.preventDefault();
    setErr(null);
    try {
      await api("/flows", { method: "POST", body: { code, name, definition: { nodes: [], edges: [] } } });
      nav(`/integrations/${code}`);
    } catch (x) { setErr((x as Error).message); }
  }

  return (
    <div className="page">
      <div className="row"><h1>Integrations</h1><div className="grow" />
        {can("flow.design") && <button className="primary" onClick={() => setCreating(true)}>New integration</button>}</div>
      <ErrorBanner error={error} />
      {creating && (
        <form className="card form" onSubmit={create}>
          <h2>New integration</h2><ErrorBanner error={err} />
          <label>Code<input value={code} onChange={(e) => setCode(e.target.value)} pattern="[A-Za-z0-9_.\-]{2,100}" required
            title="Letters, digits, _ . - (2-100 chars)" /></label>
          <label>Name<input value={name} onChange={(e) => setName(e.target.value)} required /></label>
          <div className="row"><button className="primary">Create and open designer</button>
            <button type="button" onClick={() => setCreating(false)}>Cancel</button></div>
        </form>
      )}
      {loading ? <p>Loading…</p> : !data?.items.length ? (
        <Empty title="No integrations yet">{can("flow.design") ? "Create one to open the mapping designer." : "Ask a designer to create one."}</Empty>
      ) : (
        <table><thead><tr><th>Code</th><th>Name</th><th>Latest version</th><th>Status</th></tr></thead>
          <tbody>{data.items.map((f) => (
            <tr key={f.code}><td><Link to={`/integrations/${f.code}`}>{f.code}</Link></td><td>{f.name}</td>
              <td>v{f.latest_version}</td><td><StatusBadge status={f.latest_status} /></td></tr>))}</tbody></table>
      )}
    </div>
  );
}

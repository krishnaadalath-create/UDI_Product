import { useState, type FormEvent } from "react";
import { api, type Agent, type AgentActivity, type AgentEnrollment, type AgentExecution, type Env } from "../api";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad, usePoll } from "../components/ui";

function ago(t: string | null) {
  if (!t) return "never";
  const s = Math.max(0, Math.round((Date.now() - new Date(t + (t.endsWith("Z") ? "" : "Z")).getTime()) / 1000));
  return s < 90 ? `${s}s ago` : s < 5400 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`;
}

/** Per environment: run executions entirely on one agent (data never reaches UDI). The agent's own configuration must allow it too. */
function ExecutionPanel({ agents, setErr }: { agents: Agent[]; setErr: (s: string | null) => void }) {
  const envs = useLoad(() => api<{ items: Env[] }>("/environments"), []);
  const [rev, setRev] = useState(0);
  const capable = agents.filter((a) => a.status === "ACTIVE" && a.info.allow_execution);
  return (
    <section data-testid="agent-exec" aria-label="Run executions on an agent">
      <h2>Run executions entirely on an agent</h2>
      <p className="muted small">The engine then runs inside your network. UDI sends only the integration and connection <em>names and settings</em>; the data is read, transformed and written on the agent and never passes through UDI.
        UDI receives status, counts and error codes. Connections must use secret references (the agent resolves them locally). The agent must also allow it in its own <code>agent.json</code> (<code>"allow_execution": true</code>).</p>
      {!envs.data?.items.length ? <p className="muted">Loading…</p> : (
        <table className="small"><thead><tr><th>Environment</th><th>Executions run on</th><th /></tr></thead>
          <tbody>{envs.data.items.map((e) => <EnvRow key={`${e.code}${rev}`} env={e.code} capable={capable} onChanged={() => setRev((r) => r + 1)} setErr={setErr} />)}</tbody></table>)}
      {!capable.length && <p className="small muted">No agent has enabled whole executions yet.</p>}
    </section>
  );
}

function EnvRow({ env, capable, onChanged, setErr }: { env: string; capable: Agent[]; onChanged: () => void; setErr: (s: string | null) => void }) {
  const cur = useLoad(() => api<AgentExecution>(`/environments/${env}/agent-execution`), [env]);
  const [pick, setPick] = useState("");
  const d = cur.data;
  async function save() { setErr(null); try { await api(`/environments/${env}/agent-execution`, { method: "PUT", body: { agent_id: pick } }); onChanged(); } catch (x) { setErr((x as Error).message); } }
  async function clear() { setErr(null); try { await api(`/environments/${env}/agent-execution`, { method: "DELETE" }); onChanged(); } catch (x) { setErr((x as Error).message); } }
  return (
    <tr data-testid={`exec-${env}`}><td>{env}</td>
      <td>{d?.enabled ? <><strong>agent {d.agent?.name}</strong> {d.agent && !d.agent.online && <span className="badge bad">offline</span>}</> : <span className="muted">UDI workers</span>}</td>
      <td>{d?.can_manage && (d.enabled ? <button onClick={clear}>Use UDI workers again</button> : (<div className="row">
        <select aria-label={`Agent for ${env}`} value={pick} onChange={(e) => setPick(e.target.value)}><option value="">— choose an agent —</option>{capable.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}</select>
        <button disabled={!pick} onClick={save}>Run {env} on this agent</button></div>))}</td></tr>
  );
}

export function AgentsPage() {
  const list = useLoad(() => api<{ items: Agent[]; pending: AgentEnrollment[] }>("/agents"), []);
  usePoll(true, list.reload, 5000);
  const [name, setName] = useState("");
  const [ttl, setTtl] = useState(60);
  const [open, setOpen] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [issued, setIssued] = useState<{ token: string; name: string; expires_at: string } | null>(null);
  const [activity, setActivity] = useState<{ agent: Agent; rows: AgentActivity[] } | null>(null);
  const url = window.location.origin;

  async function create(e: FormEvent) {
    e.preventDefault(); setErr(null);
    try { setIssued(await api("/agents/enrollments", { method: "POST", body: { name, ttl_minutes: ttl } })); setOpen(false); setName(""); list.reload(); }
    catch (x) { setErr((x as Error).message); }
  }
  const act = async (fn: () => Promise<unknown>) => { setErr(null); try { await fn(); list.reload(); } catch (x) { setErr((x as Error).message); } };
  const state = (a: Agent) => (a.status === "REVOKED" ? "REVOKED" : a.online ? "ONLINE" : "OFFLINE");

  return (
    <div className="page">
      <div className="row"><h1>Secure Agents</h1><div className="grow" /><button className="primary" onClick={() => setOpen(true)}>Add agent</button></div>
      <p className="muted">A Secure Agent runs inside your network and connects <strong>outbound only</strong> to UDI. It reaches internal databases, APIs and SFTP servers on UDI's behalf,
        but only the destinations in <em>its own</em> allowlist, and credentials never leave your network: UDI stores only their names.</p>
      <ErrorBanner error={err ?? list.error} />
      {issued && (
        <div className="banner ok" role="status"><strong>Copy this now — the enrolment token is shown once and works once (expires {fmtTime(issued.expires_at)}).</strong>
          <p className="small">On a machine in your network (Python 3.11+ with UDI installed):</p>
          <pre className="mono small">{`python -m udi.agent enroll --url ${url} --token ${issued.token} --name ${issued.name}`}</pre>
          <p className="small">Then edit the generated <code>agent.json</code>: the policy starts <strong>empty, so the agent refuses everything</strong> until you list
            <code> allowed_types</code>, <code>allowed_hosts</code> (e.g. <code>["erp.corp.local", "10.4.0.0/16"]</code>) and/or <code>allowed_dirs</code>. Provide credentials in a local
            secrets file or <code>UDI_AGENT_SECRET_&lt;NAME&gt;</code> variables, then start it with <code>python -m udi.agent run</code>.</p>
          <button onClick={() => navigator.clipboard?.writeText(`python -m udi.agent enroll --url ${url} --token ${issued.token} --name ${issued.name}`)}>Copy command</button>{" "}
          <button onClick={() => setIssued(null)}>I have saved it</button></div>)}
      {open && (
        <form className="card form" onSubmit={create}>
          <h2>Add a Secure Agent</h2>
          <label>Name<input required value={name} pattern="[A-Za-z0-9][A-Za-z0-9_. \-]{1,99}" onChange={(e) => setName(e.target.value)} title="Letters, digits, space, . _ - (2-100 chars)" /></label>
          <label>Token valid for (minutes)<input type="number" min={5} max={1440} value={ttl} onChange={(e) => setTtl(+e.target.value)} /></label>
          <div className="row"><button className="primary">Create enrolment token</button><button type="button" onClick={() => setOpen(false)}>Cancel</button></div>
        </form>)}
      {list.loading && !list.data ? <p>Loading…</p> : !list.data?.items.length ? <Empty title="No agents yet">Add one to reach systems that are not exposed to the internet.</Empty> : (
        <table><thead><tr><th>Name</th><th>State</th><th>Version</th><th>Host</th><th>Last heartbeat</th><th>Policy</th><th>Key</th><th /></tr></thead>
          <tbody>{list.data.items.map((a) => (
            <tr key={a.id}><td>{a.name}</td><td><StatusBadge status={state(a)} /></td>
              <td>{a.version || "?"} {a.outdated && <span className="badge warn" title="Below the minimum supported version: it will not receive work">outdated</span>}</td>
              <td className="small">{a.hostname}<br /><span className="muted">{a.platform}</span></td><td>{ago(a.last_heartbeat)}</td>
              <td className="small">{(a.info.allowed_types ?? []).join(", ") || <span className="err">nothing allowed</span>}<br />
                <span className="muted">{a.info.allowed_hosts_count ?? 0} host rule(s) · {a.info.allowed_dirs_count ?? 0} dir(s)</span><br />
                <span className="muted">{a.info.allow_execution ? `whole executions: allowed (${a.info.active_runs ?? 0}/${a.info.run_capacity ?? "?"} running)` : "whole executions: not allowed"}</span></td>
              <td className="mono small" title={a.fingerprint}>{a.fingerprint.slice(0, 18)}…<br /><span className="muted">{a.key_rotated_at ? `rotated ${ago(a.key_rotated_at)}` : "original"}</span></td>
              <td><div className="row"><button onClick={async () => { try { setActivity({ agent: a, rows: (await api<{ items: AgentActivity[] }>(`/agents/${a.id}/activity`)).items }); } catch (x) { setErr((x as Error).message); } }}>Activity</button>
                {a.status === "ACTIVE" && <button className="danger-outline" onClick={() => { if (window.confirm(`Revoke "${a.name}"? It stops working immediately and queued work for it fails.`)) act(() => api(`/agents/${a.id}/revoke`, { method: "POST" })); }}>Revoke</button>}</div></td></tr>))}</tbody></table>)}
      <ExecutionPanel agents={list.data?.items ?? []} setErr={setErr} />
      {(list.data?.pending.length ?? 0) > 0 && (<><h2>Waiting to be enrolled</h2>
        <table className="small"><tbody>{list.data!.pending.map((p) => (
          <tr key={p.id}><td>{p.name}</td><td className="muted">token expires {fmtTime(p.expires_at)}</td>
            <td><button onClick={() => act(() => api(`/agents/enrollments/${p.id}`, { method: "DELETE" }))}>Cancel token</button></td></tr>))}</tbody></table></>)}
      {activity && (
        <div className="card"><div className="row"><h3>Recent activity — {activity.agent.name}</h3><div className="grow" /><button onClick={() => setActivity(null)}>Close</button></div>
          <p className="muted small">Metadata only. UDI never records the data an agent moves.</p>
          {!activity.rows.length ? <Empty title="No instructions yet" /> : (
            <table className="small"><thead><tr><th>When</th><th>Operation</th><th>Type</th><th>Destination</th><th>Outcome</th><th>Time</th><th>Bytes out/in</th></tr></thead>
              <tbody>{activity.rows.map((r, i) => (
                <tr key={i}><td>{fmtTime(r.created_at)}</td><td>{r.op}</td><td>{r.connector_type}</td><td className="mono">{r.destination || "—"}</td>
                  <td><StatusBadge status={r.status} />{r.error_code && <span className="muted"> {r.error_code}</span>}</td><td>{r.ms === null ? "—" : `${r.ms} ms`}</td>
                  <td>{r.bytes_out.toLocaleString()} / {r.bytes_in.toLocaleString()}</td></tr>))}</tbody></table>)}</div>)}
    </div>
  );
}

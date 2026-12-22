import { useState, type FormEvent } from "react";
import { api, type AvailableAgent, type Connection, type Env } from "../api";
import { useAuth } from "../auth";
import { CONNECTION_HINTS } from "../flowModel";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad } from "../components/ui";
import { DatabaseConnectionForm } from "../components/DatabaseEditors";

type KV = { k: string; v: string };

function KVEditor({ label, rows, onChange, secret, suggestions = [], listId }: { label: string; rows: KV[]; onChange: (r: KV[]) => void; secret?: boolean;
  suggestions?: string[]; listId?: string }) {
  return (
    <fieldset><legend>{label}</legend>
      {listId && <datalist id={listId}>{suggestions.map((x) => <option key={x} value={x} />)}</datalist>}
      {rows.map((r, i) => (
        <div className="row" key={i}>
          <input aria-label={`${label} name`} placeholder="name" list={listId} value={r.k} onChange={(e) => onChange(rows.map((x, j) => j === i ? { ...x, k: e.target.value } : x))} />
          <input aria-label={`${label} value`} placeholder="value" type={secret ? "password" : "text"} autoComplete="off" className="grow"
            value={r.v} onChange={(e) => onChange(rows.map((x, j) => j === i ? { ...x, v: e.target.value } : x))} />
          <button type="button" onClick={() => onChange(rows.filter((_, j) => j !== i))} aria-label="Remove row">✕</button>
        </div>))}
      <button type="button" onClick={() => onChange([...rows, { k: "", v: "" }])}>+ Add</button>
    </fieldset>
  );
}

function EnvConfig({ conn, env, onSaved }: { conn: Connection; env: Env; onSaved: () => void }) {
  const { can } = useAuth();
  const cur = conn.environments.find((e) => e.environment === env.code);
  const [settings, setSettings] = useState<KV[]>(Object.entries(cur?.settings ?? {}).map(([k, v]) => ({ k, v: String(v) })));
  const [secrets, setSecrets] = useState<KV[]>([]);
  const [agentId, setAgentId] = useState<string>(cur?.agent_id ?? "");
  const [refs, setRefs] = useState<KV[]>(Object.entries(cur?.secret_refs ?? {}).map(([k, v]) => ({ k, v })));
  const agents = useLoad(() => api<{ items: AvailableAgent[] }>("/agents/available").catch(() => ({ items: [] as AvailableAgent[] })), []);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const editable = can("connection.manage", env.code);
  const isDb = conn.connector_type === "database";
  const [raw, setRaw] = useState(false);
  const asObj = Object.fromEntries(settings.filter((s) => s.k).map((s) => [s.k, s.v]));
  const setFromObj = (o: Record<string, string>) => setSettings(Object.entries(o).filter(([, v]) => v !== "").map(([k, v]) => ({ k, v })));
  const pw = secrets.find((s) => s.k === "password")?.v ?? "";

  async function run(fn: () => Promise<string>) {
    setBusy(true); setMsg(null);
    try { setMsg({ ok: true, text: await fn() }); onSaved(); } catch (e) { setMsg({ ok: false, text: (e as Error).message }); } finally { setBusy(false); }
  }
  const save = (e: FormEvent) => { e.preventDefault(); run(async () => {
    await api(`/connections/${conn.code}/environments/${env.code}`, { method: "PUT", body: {
      settings: Object.fromEntries(settings.filter((s) => s.k).map((s) => [s.k, s.v])),
      ...(agentId ? { agent_id: agentId, secret_refs: Object.fromEntries(refs.filter((s) => s.k).map((s) => [s.k, s.v])) }
        : { secrets: Object.fromEntries(secrets.filter((s) => s.k).map((s) => [s.k, s.v])) }) } });
    setSecrets([]);
    return "Saved. Secrets are stored in the secrets manager and are never shown again.";
  }); };
  const test = () => run(async () => {
    const r = await api<{ ok: boolean; message: string }>(`/connections/${conn.code}/test?environment=${env.code}`, { method: "POST" });
    if (!r.ok) throw new Error(r.message);
    return "Connection test succeeded.";
  });

  return (
    <form className="card" onSubmit={save}>
      <div className="row"><h3>{env.code}</h3>{cur ? <StatusBadge status={cur.status} /> : <span className="muted">not configured</span>}
        {cur?.has_secret && <span className="muted small">secret stored</span>}
        {cur?.agent_name && <span className="badge neutral" title="Runs inside your network">via agent {cur.agent_name}</span>}
        {cur?.last_tested_at && <span className="muted small">tested {fmtTime(cur.last_tested_at)}</span>}</div>
      <fieldset disabled={!editable || busy} className="plain">
        {isDb && !raw
          ? <DatabaseConnectionForm settings={asObj} onChange={setFromObj} />
          : <KVEditor label="Settings" rows={settings} onChange={setSettings} suggestions={CONNECTION_HINTS[conn.connector_type]?.settings} listId={`s-${conn.code}-${env.code}`} />}
        {isDb && <label className="check small"><input type="checkbox" checked={raw} onChange={(e) => setRaw(e.target.checked)} />Edit the raw settings</label>}
        {(agents.data?.items.length ?? 0) > 0 && (
          <label>Run through a Secure Agent<select value={agentId} onChange={(e) => setAgentId(e.target.value)}>
            <option value="">— no: connect directly from UDI —</option>{agents.data!.items.map((a) => <option key={a.id} value={a.id}>{a.name}{a.online ? "" : " (offline)"}</option>)}</select>
            <small className="muted">Use an agent for systems inside your network. Credentials then stay on the agent.</small></label>)}
        {agentId
          ? <KVEditor label="Secret references (names resolved on the agent)" rows={refs} onChange={setRefs} suggestions={CONNECTION_HINTS[conn.connector_type]?.secrets} listId={`r-${conn.code}-${env.code}`} />
          : isDb && !raw
            ? <label>Password (write-only){cur?.has_secret && <span className="muted small"> · a password is stored; leave empty to keep it</span>}
                <input type="password" autoComplete="new-password" value={pw} onChange={(e) => setSecrets(e.target.value ? [{ k: "password", v: e.target.value }] : [])} /></label>
            : <KVEditor label="Secrets (write-only)" rows={secrets} onChange={setSecrets} secret suggestions={CONNECTION_HINTS[conn.connector_type]?.secrets} listId={`k-${conn.code}-${env.code}`} />}
      </fieldset>
      {msg && <div className={`banner ${msg.ok ? "ok" : "bad"}`} role="status">{msg.text}</div>}
      {editable ? <div className="row"><button className="primary" disabled={busy}>Save</button>
        <button type="button" disabled={busy || !cur} onClick={test}>Test connection</button></div>
        : <p className="muted small">You do not have permission to change this environment.</p>}
    </form>
  );
}

export function ConnectionsPage() {
  const { can } = useAuth();
  const conns = useLoad(() => api<{ items: Connection[] }>("/connections"), []);
  const envs = useLoad(() => api<{ items: Env[] }>("/environments"), []);
  const types = useLoad(() => api<{ items: { connector_type: string }[] }>("/connector-types"), []);
  const [open, setOpen] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [form, setForm] = useState({ code: "", name: "", connector_type: "csv" });
  const [err, setErr] = useState<string | null>(null);

  async function create(e: FormEvent) {
    e.preventDefault(); setErr(null);
    try { await api("/connections", { method: "POST", body: form }); setCreating(false); setOpen(form.code); conns.reload(); }
    catch (x) { setErr((x as Error).message); }
  }

  return (
    <div className="page">
      <div className="row"><h1>Connections</h1><div className="grow" />
        {can("connection.manage") && <button className="primary" onClick={() => setCreating(true)}>New connection</button>}</div>
      <p className="muted">A connection is defined once; its endpoint and credentials are configured per environment.</p>
      <ErrorBanner error={conns.error ?? envs.error} />
      {creating && (
        <form className="card form" onSubmit={create}>
          <h2>New connection</h2><ErrorBanner error={err} />
          <label>Code<input value={form.code} required pattern="[A-Za-z0-9_.\-]{2,100}" onChange={(e) => setForm({ ...form, code: e.target.value })} /></label>
          <label>Name<input value={form.name} required onChange={(e) => setForm({ ...form, name: e.target.value })} /></label>
          <label>Connector<select value={form.connector_type} onChange={(e) => setForm({ ...form, connector_type: e.target.value })}>
            {(types.data?.items ?? []).map((t) => <option key={t.connector_type}>{t.connector_type}</option>)}</select></label>
          <div className="row"><button className="primary">Create</button><button type="button" onClick={() => setCreating(false)}>Cancel</button></div>
        </form>)}
      {conns.loading ? <p>Loading…</p> : !conns.data?.items.length ? <Empty title="No connections yet" /> :
        conns.data.items.map((c) => (
          <section key={c.code} className="card">
            <div className="row"><h2>{c.name}</h2><span className="mono muted">{c.code}</span><span className="badge neutral">{c.connector_type}</span>
              <div className="grow" /><button onClick={() => setOpen(open === c.code ? null : c.code)} aria-expanded={open === c.code}>
                {open === c.code ? "Hide environments" : "Configure environments"}</button></div>
            {open === c.code && <div className="grid">{(envs.data?.items ?? []).map((e) =>
              <EnvConfig key={`${c.code}-${e.code}`} conn={c} env={e} onSaved={conns.reload} />)}</div>}
          </section>))}
    </div>
  );
}

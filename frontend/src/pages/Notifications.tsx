import { useState, type FormEvent } from "react";
import { api, type Channel, type Env, type FlowSummary, type NotificationEvent, type NotificationRecord } from "../api";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad } from "../components/ui";

type Draft = { name: string; kind: Channel["kind"]; events: string[]; environments: string[]; flows: string[]; throttle_seconds: number; enabled: boolean;
  host: string; port: number; security: string; username: string; from: string; to: string; url: string; password: string; signing_secret: string };
const blank = (): Draft => ({ name: "", kind: "teams", events: ["execution.failed", "execution.partial"], environments: [], flows: [], throttle_seconds: 300, enabled: true,
  host: "", port: 587, security: "starttls", username: "", from: "", to: "", url: "", password: "", signing_secret: "" });

function Check({ label, checked, onChange, help }: { label: string; checked: boolean; onChange: (v: boolean) => void; help?: string }) {
  return <label className="check" title={help}><input type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} />{label}</label>;
}
const toggle = (arr: string[], v: string, on: boolean) => (on ? [...new Set([...arr, v])] : arr.filter((x) => x !== v));

function Editor({ editing, events, envs, flows, onDone, onCancel }: { editing: Channel | null; events: NotificationEvent[]; envs: Env[]; flows: FlowSummary[];
  onDone: () => void; onCancel: () => void }) {
  const [d, setD] = useState<Draft>(editing ? { ...blank(), name: editing.name, kind: editing.kind, events: editing.events, environments: editing.environments,
    flows: editing.flows, throttle_seconds: editing.throttle_seconds, enabled: editing.enabled, host: String(editing.settings.host ?? ""),
    port: Number(editing.settings.port ?? 587), security: String(editing.settings.security ?? "starttls"), username: String(editing.settings.username ?? ""),
    from: String(editing.settings.from ?? ""), to: ((editing.settings.to as string[]) ?? []).join(", ") } : blank());
  const [err, setErr] = useState<string | null>(null);
  const set = (p: Partial<Draft>) => setD((x) => ({ ...x, ...p }));

  async function save(e: FormEvent) {
    e.preventDefault(); setErr(null);
    const secrets: Record<string, string> = {};
    if (d.kind === "email" && d.password) secrets.password = d.password;
    if (d.kind !== "email" && d.url) secrets.url = d.url;
    if (d.kind === "webhook" && d.signing_secret) secrets.signing_secret = d.signing_secret;
    const settings = d.kind === "email" ? { host: d.host, port: d.port, security: d.security, username: d.username || undefined, from: d.from,
      to: d.to.split(/[,\s]+/).filter(Boolean) } : {};
    const body = { name: d.name, kind: d.kind, settings, secrets, events: d.events, environments: d.environments, flows: d.flows,
      throttle_seconds: d.throttle_seconds, enabled: d.enabled };
    try {
      if (editing) await api(`/notifications/channels/${editing.id}`, { method: "PUT", body });
      else await api("/notifications/channels", { method: "POST", body });
      onDone();
    } catch (x) { setErr((x as Error).message); }
  }
  const secretHint = editing?.has_secret ? "Leave blank to keep the stored value" : "";
  return (
    <form className="card" onSubmit={save}>
      <h2>{editing ? `Edit ${editing.name}` : "New notification channel"}</h2><ErrorBanner error={err} />
      <div className="row">
        <label>Name<input required value={d.name} onChange={(e) => set({ name: e.target.value })} /></label>
        <label>Type<select disabled={!!editing} value={d.kind} onChange={(e) => set({ kind: e.target.value as Channel["kind"] })}>
          <option value="teams">Microsoft Teams</option><option value="email">Email</option><option value="webhook">Webhook</option></select></label>
      </div>
      {d.kind === "email" ? (<fieldset><legend>Mail server</legend>
        <div className="row"><label>Host<input required value={d.host} onChange={(e) => set({ host: e.target.value })} /></label>
          <label>Port<input type="number" min={1} max={65535} value={d.port} onChange={(e) => set({ port: +e.target.value })} /></label>
          <label>Security<select value={d.security} onChange={(e) => set({ security: e.target.value })}><option value="starttls">STARTTLS</option><option value="ssl">SSL/TLS</option><option value="none">None</option></select></label></div>
        <div className="row"><label>Username (optional)<input value={d.username} autoComplete="off" onChange={(e) => set({ username: e.target.value })} /></label>
          <label>Password (write-only)<input type="password" autoComplete="new-password" placeholder={secretHint} value={d.password} onChange={(e) => set({ password: e.target.value })} /></label></div>
        <div className="row"><label>From<input required type="email" value={d.from} onChange={(e) => set({ from: e.target.value })} /></label>
          <label className="grow">To (comma separated, max 20)<input required value={d.to} onChange={(e) => set({ to: e.target.value })} /></label></div></fieldset>
      ) : (<fieldset><legend>{d.kind === "teams" ? "Teams webhook" : "Webhook"}</legend>
        <label>{d.kind === "teams" ? "Workflows webhook URL (write-only)" : "Destination URL (write-only)"}
          <input type="password" autoComplete="off" required={!editing?.has_secret} placeholder={secretHint || "https://…"} value={d.url} onChange={(e) => set({ url: e.target.value })} />
          <small className="muted">Must be https and publicly reachable; private and internal addresses are blocked.</small></label>
        {d.kind === "webhook" && <label>Signing secret (optional, write-only)<input type="password" autoComplete="new-password" value={d.signing_secret} onChange={(e) => set({ signing_secret: e.target.value })} />
          <small className="muted">If set, each request carries X-UDI-Signature = HMAC-SHA256 of "timestamp.body" so the receiver can verify it.</small></label>}</fieldset>)}
      <fieldset><legend>Send when…</legend>
        {events.map((ev) => <Check key={ev.event} label={ev.label} help={ev.help} checked={d.events.includes(ev.event)} onChange={(v) => set({ events: toggle(d.events, ev.event, v) })} />)}
        {d.events.length === 0 && <small className="err">Select at least one event.</small>}</fieldset>
      <fieldset><legend>Only for (leave all unchecked = everything)</legend>
        <div className="row"><strong className="small">Environments</strong>{envs.map((x) => <Check key={x.code} label={x.code} checked={d.environments.includes(x.code)} onChange={(v) => set({ environments: toggle(d.environments, x.code, v) })} />)}</div>
        <div className="row"><strong className="small">Integrations</strong>{flows.map((f) => <Check key={f.code} label={f.code} checked={d.flows.includes(f.code)} onChange={(v) => set({ flows: toggle(d.flows, f.code, v) })} />)}</div></fieldset>
      <label>Repeat-alert limit (seconds)<input type="number" min={0} max={86400} value={d.throttle_seconds} onChange={(e) => set({ throttle_seconds: +e.target.value })} />
        <small className="muted">Failure alerts for the same integration and environment are sent at most once per this period; the rest are recorded as suppressed. 0 = no limit.</small></label>
      <Check label="Enabled" checked={d.enabled} onChange={(v) => set({ enabled: v })} />
      <div className="row"><button className="primary" disabled={!d.events.length}>{editing ? "Save changes" : "Create channel"}</button><button type="button" onClick={onCancel}>Cancel</button></div>
    </form>);
}

export function NotificationsPage() {
  const ch = useLoad(() => api<{ items: Channel[] }>("/notifications/channels"), []);
  const evs = useLoad(() => api<{ items: NotificationEvent[] }>("/notifications/events"), []);
  const envs = useLoad(() => api<{ items: Env[] }>("/environments"), []);
  const flows = useLoad(() => api<{ items: FlowSummary[] }>("/flows"), []);
  const [status, setStatus] = useState("");
  const hist = useLoad(() => api<{ items: NotificationRecord[] }>(`/notifications/history?limit=100${status ? `&status=${status}` : ""}`), [status]);
  const [editor, setEditor] = useState<{ editing: Channel | null } | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [result, setResult] = useState<{ id: string; ok: boolean; text: string } | null>(null);
  const act = async (fn: () => Promise<unknown>) => { setErr(null); try { await fn(); ch.reload(); hist.reload(); } catch (e) { setErr((e as Error).message); } };
  const label = (e: string) => evs.data?.items.find((x) => x.event === e)?.label ?? e;

  return (
    <div className="page">
      <div className="row"><h1>Notifications</h1><div className="grow" /><button className="primary" onClick={() => setEditor({ editing: null })}>New channel</button></div>
      <p className="muted">Get told when integrations fail, partially succeed, or cannot run. Messages contain run details only — never your data. Webhook URLs, passwords and signing keys are stored encrypted and never shown again.</p>
      <ErrorBanner error={err ?? ch.error} />
      {editor && <Editor key={editor.editing?.id ?? "new"} editing={editor.editing} events={evs.data?.items ?? []} envs={envs.data?.items ?? []} flows={flows.data?.items ?? []}
        onDone={() => { setEditor(null); ch.reload(); }} onCancel={() => setEditor(null)} />}
      {ch.loading && !ch.data ? <p>Loading…</p> : !ch.data?.items.length ? <Empty title="No notification channels">Create one to receive alerts in Teams, email or your own system.</Empty> : (
        <table><thead><tr><th>Name</th><th>Type</th><th>Destination</th><th>Sends</th><th>Scope</th><th /></tr></thead>
          <tbody>{ch.data.items.map((c) => (
            <tr key={c.id}><td>{c.name}{!c.enabled && <span className="badge neutral"> disabled</span>}</td><td>{c.kind}</td><td className="mono small">{c.destination || "—"}</td>
              <td className="small">{c.events.map(label).join(", ")}</td>
              <td className="small">{c.environments.length ? c.environments.join(", ") : "all environments"} · {c.flows.length ? c.flows.join(", ") : "all integrations"}</td>
              <td><div className="row">
                <button onClick={async () => { setResult(null); try { const r = await api<{ ok: boolean; error: string }>(`/notifications/channels/${c.id}/test`, { method: "POST" });
                  setResult({ id: c.id, ok: r.ok, text: r.ok ? "Test message delivered." : `Test failed: ${r.error}` }); } catch (e) { setResult({ id: c.id, ok: false, text: (e as Error).message }); } }}>Send test</button>
                <button onClick={() => setEditor({ editing: c })}>Edit</button>
                <button onClick={() => act(() => api(`/notifications/channels/${c.id}/${c.enabled ? "disable" : "enable"}`, { method: "POST" }))}>{c.enabled ? "Disable" : "Enable"}</button>
                <button className="danger-outline" onClick={() => { if (window.confirm(`Delete channel "${c.name}" and its delivery history?`)) act(() => api(`/notifications/channels/${c.id}`, { method: "DELETE" })); }}>Delete</button></div>
                {result?.id === c.id && <div className={`banner ${result.ok ? "ok" : "bad"}`} role="status">{result.text}</div>}</td></tr>))}</tbody></table>)}
      <div className="row"><h2>Delivery history</h2><div className="grow" />
        <label className="inline">Status<select value={status} onChange={(e) => setStatus(e.target.value)}><option value="">all</option>
          {["PENDING", "SENT", "ABANDONED", "SUPPRESSED"].map((s) => <option key={s}>{s}</option>)}</select></label><button onClick={hist.reload}>Refresh</button></div>
      {!hist.data?.items.length ? <Empty title="Nothing sent yet" /> : (
        <table className="small"><thead><tr><th>When</th><th>Channel</th><th>Message</th><th>Status</th><th>Tries</th><th>Detail</th><th /></tr></thead>
          <tbody>{hist.data.items.map((h) => (
            <tr key={h.id}><td>{fmtTime(h.created_at)}</td><td>{h.channel}</td><td>{h.title || label(h.event)}</td><td><StatusBadge status={h.status} /></td><td>{h.attempts}</td>
              <td>{h.last_error}{h.status === "PENDING" && h.next_attempt_at && h.attempts > 0 ? ` · retrying ${fmtTime(h.next_attempt_at)}` : ""}</td>
              <td>{h.status === "ABANDONED" && <button onClick={() => act(() => api(`/notifications/history/${h.id}/retry`, { method: "POST" }))}>Retry</button>}</td></tr>))}</tbody></table>)}
    </div>
  );
}

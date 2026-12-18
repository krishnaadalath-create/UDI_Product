import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { ApiError, api, type Blackout, type Env, type FlowSummary, type Schedule, type ScheduleCore, type ScheduleHistoryItem,
  type Trigger, type UpcomingTime } from "../api";
import { useAuth } from "../auth";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad } from "../components/ui";

const DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"];
const ZONES: string[] = (() => {
  try { const z = (Intl as unknown as { supportedValuesOf?: (k: string) => string[] }).supportedValuesOf?.("timeZone"); if (z?.length) return ["UTC", ...z.filter((x) => x !== "UTC")]; } catch { /* fall through */ }
  return ["UTC", "America/New_York", "America/Chicago", "America/Los_Angeles", "Europe/London", "Europe/Berlin", "Asia/Kolkata", "Asia/Tokyo", "Australia/Sydney"];
})();

export function describe(kind: string, spec: Record<string, unknown>): string {
  if (kind === "interval") return `every ${spec.every} ${spec.unit}`;
  if (kind === "cron") return `cron ${spec.expr}`;
  const m = spec.monthly as { day: number | string; time: string } | undefined;
  if (m) return `monthly on ${m.day === "last" ? "the last day" : m.day === "last_business" ? "the last business day" : `day ${m.day}`} at ${m.time}`;
  return `${(spec.dates as string[] | undefined)?.length ?? 0} specific date(s)`;
}

type Draft = ScheduleCore & { flow: string; environment: string; calMode: "monthly" | "dates"; datesText: string };
const blank = (flow = "", environment = ""): Draft => ({ name: "", kind: "cron", spec: { expr: "0 2 * * *" }, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
  version: null, blackouts: [], retry: { max_retries: 0, delay_seconds: 300 }, misfire_grace_seconds: 300, flow, environment, calMode: "monthly", datesText: "" });

function SpecEditor({ d, set }: { d: Draft; set: (p: Partial<Draft>) => void }) {
  const spec = d.spec as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
  if (d.kind === "interval") return (
    <div className="row"><label>Every<input type="number" min={1} value={spec.every ?? 1} onChange={(e) => set({ spec: { ...spec, every: +e.target.value } })} /></label>
      <label>Unit<select value={spec.unit ?? "minutes"} onChange={(e) => set({ spec: { ...spec, unit: e.target.value } })}>
        {["minutes", "hours", "days"].map((u) => <option key={u}>{u}</option>)}</select></label>
      <span className="muted small">Counted as elapsed time from creation; minimum 1 minute.</span></div>);
  if (d.kind === "cron") return (
    <div><label>Cron expression (minute hour day-of-month month day-of-week)
      <input className="mono" value={spec.expr ?? ""} onChange={(e) => set({ spec: { expr: e.target.value } })} /></label>
      <div className="row">{[["Every 15 min", "*/15 * * * *"], ["Hourly", "0 * * * *"], ["Daily 02:00", "0 2 * * *"], ["Weekdays 06:30", "30 6 * * 1-5"], ["Mondays 08:00", "0 8 * * 1"]].map(([l, e]) =>
        <button type="button" key={l} onClick={() => set({ spec: { expr: e } })}>{l}</button>)}</div></div>);
  return (
    <div><div className="row"><label className="check"><input type="radio" checked={d.calMode === "monthly"} onChange={() => set({ calMode: "monthly", spec: { monthly: { day: 1, time: "02:00" } } })} />Monthly</label>
      <label className="check"><input type="radio" checked={d.calMode === "dates"} onChange={() => set({ calMode: "dates", spec: { dates: [] } })} />Specific dates</label></div>
      {d.calMode === "monthly" ? (
        <div className="row"><label>Day<select value={String(spec.monthly?.day ?? 1)} onChange={(e) => set({ spec: { monthly: { ...spec.monthly, day: /^\d+$/.test(e.target.value) ? +e.target.value : e.target.value } } })}>
          {Array.from({ length: 31 }, (_, i) => i + 1).map((n) => <option key={n}>{n}</option>)}<option value="last">last day</option><option value="last_business">last business day</option></select></label>
          <label>Time<input type="time" value={spec.monthly?.time ?? "02:00"} onChange={(e) => set({ spec: { monthly: { ...spec.monthly, time: e.target.value } } })} /></label>
          <span className="muted small">Day 31 in a shorter month runs on its last day.</span></div>
      ) : (
        <label>One local date-time per line (e.g. 2026-12-31T23:00)
          <textarea rows={4} value={d.datesText} onChange={(e) => set({ datesText: e.target.value, spec: { dates: e.target.value.split("\n").map((x) => x.trim()).filter(Boolean) } })} /></label>)}
    </div>);
}

function BlackoutEditor({ rows, onChange }: { rows: Blackout[]; onChange: (r: Blackout[]) => void }) {
  const upd = (i: number, p: Partial<Blackout>) => onChange(rows.map((r, j) => (j === i ? { ...r, ...p } : r)));
  return (
    <fieldset><legend>Blackout windows (no runs fire inside these, in the schedule's time zone)</legend>
      {rows.map((r, i) => (
        <div className="rowcard" key={i}>
          <div className="row">{DAYS.map((dy) => <label key={dy} className="check"><input type="checkbox" checked={!!r.days?.includes(dy)}
            onChange={(e) => upd(i, { days: e.target.checked ? [...(r.days ?? []), dy] : (r.days ?? []).filter((x) => x !== dy) })} />{dy}</label>)}</div>
          <div className="row"><label>From time<input type="time" value={r.start ?? ""} onChange={(e) => upd(i, { start: e.target.value || undefined })} /></label>
            <label>To time<input type="time" value={r.end ?? ""} onChange={(e) => upd(i, { end: e.target.value || undefined })} /></label>
            <label>From date<input type="date" value={r.from ?? ""} onChange={(e) => upd(i, { from: e.target.value || undefined })} /></label>
            <label>To date<input type="date" value={r.to ?? ""} onChange={(e) => upd(i, { to: e.target.value || undefined })} /></label>
            <button type="button" onClick={() => onChange(rows.filter((_, j) => j !== i))}>Remove</button></div>
          <span className="muted small">Times wrap past midnight (22:00 → 06:00). Leave days empty for every day.</span>
        </div>))}
      <button type="button" onClick={() => onChange([...rows, {}])}>+ Add blackout</button>
    </fieldset>);
}

function History({ s }: { s: Schedule }) {
  const h = useLoad(() => api<{ items: ScheduleHistoryItem[] }>(`/schedules/${s.id}/history?limit=50`), [s.id]);
  return (
    <div className="card"><div className="row"><h3>History — {s.name}</h3><div className="grow" /><button onClick={h.reload}>Refresh</button></div>
      <ErrorBanner error={h.error} />
      {!h.data?.items.length ? <Empty title="Nothing has fired yet" /> : (
        <table className="small"><thead><tr><th>Due</th><th>Outcome</th><th>Source</th><th>Run</th><th>Final</th><th>Retries</th><th>Detail</th></tr></thead>
          <tbody>{h.data.items.map((x, i) => (
            <tr key={i}><td>{fmtTime(x.scheduled_for)}</td><td><StatusBadge status={x.outcome} /></td><td>{x.origin.toLowerCase()}</td>
              <td>{x.run_id ? <Link to={`/executions/${x.run_id}`}>open</Link> : "—"}</td><td>{x.final_status ? <StatusBadge status={x.final_status} /> : "—"}</td>
              <td>{x.retries_used}</td><td className="small">{x.detail}</td></tr>))}</tbody></table>)}</div>);
}

function Editor({ initial, editing, flows, envs, onDone, onCancel }: { initial: Draft; editing: Schedule | null; flows: FlowSummary[]; envs: Env[];
  onDone: () => void; onCancel: () => void }) {
  const [d, setD] = useState<Draft>(initial);
  const [err, setErr] = useState<string | null>(null);
  const [prev, setPrev] = useState<{ times: UpcomingTime[] } | { error: string } | null>(null);
  const set = (p: Partial<Draft>) => setD((x) => ({ ...x, ...p }));
  const key = JSON.stringify([d.kind, d.spec, d.timezone, d.blackouts]);
  useEffect(() => { // live, server-computed preview (the server is the single source of truth for timing)
    const t = setTimeout(async () => {
      try { setPrev(await api("/schedules/preview", { method: "POST", body: { kind: d.kind, spec: d.spec, timezone: d.timezone, blackouts: d.blackouts, count: 5 } })); }
      catch (e) { setPrev({ error: (e as Error).message }); }
    }, 350);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  async function save(e: FormEvent) {
    e.preventDefault(); setErr(null);
    const core: ScheduleCore = { name: d.name, kind: d.kind, spec: d.spec, timezone: d.timezone, version: d.version, blackouts: d.blackouts, retry: d.retry,
      misfire_grace_seconds: d.misfire_grace_seconds };
    try {
      if (editing) await api(`/schedules/${editing.id}`, { method: "PUT", body: core });
      else await api("/schedules", { method: "POST", body: { ...core, flow: d.flow, environment: d.environment } });
      onDone();
    } catch (x) { setErr((x as ApiError).message); }
  }
  return (
    <form className="card" onSubmit={save}>
      <h2>{editing ? `Edit ${editing.name}` : "New schedule"}</h2><ErrorBanner error={err} />
      <div className="row"><label>Name<input required value={d.name} onChange={(e) => set({ name: e.target.value })} /></label>
        <label>Integration<select required disabled={!!editing} value={d.flow} onChange={(e) => set({ flow: e.target.value })}><option value="">— select —</option>
          {flows.map((f) => <option key={f.code}>{f.code}</option>)}</select></label>
        <label>Environment<select required disabled={!!editing} value={d.environment} onChange={(e) => set({ environment: e.target.value })}><option value="">— select —</option>
          {envs.map((x) => <option key={x.code}>{x.code}</option>)}</select></label>
        <label>Version<select value={d.version ?? ""} onChange={(e) => set({ version: e.target.value ? +e.target.value : null })}>
          <option value="">latest deployed</option>{[1, 2, 3, 4, 5].map((v) => <option key={v} value={v}>pin v{v}</option>)}</select></label></div>
      <div className="row"><label>Type<select value={d.kind} onChange={(e) => {
        const k = e.target.value; set({ kind: k, spec: k === "interval" ? { every: 1, unit: "hours" } : k === "cron" ? { expr: "0 2 * * *" } : { monthly: { day: 1, time: "02:00" } }, calMode: "monthly" });
      }}><option value="cron">Cron</option><option value="interval">Interval</option><option value="calendar">Calendar</option></select></label>
        <label>Time zone<input list="zones" value={d.timezone} onChange={(e) => set({ timezone: e.target.value })} /></label>
        <datalist id="zones">{ZONES.map((z) => <option key={z} value={z} />)}</datalist></div>
      <SpecEditor d={d} set={set} />
      <div className="card" aria-live="polite"><strong>Next runs</strong>{!prev ? <span className="muted"> …</span> : "error" in prev ? <div className="banner bad">{prev.error}</div> : (
        <ul>{prev.times.map((t) => <li key={t.at}>{t.local}{t.blocked_by_blackout && <span className="badge warn"> blocked by blackout</span>}</li>)}</ul>)}</div>
      <BlackoutEditor rows={d.blackouts} onChange={(r) => set({ blackouts: r })} />
      <fieldset><legend>If a run fails</legend><div className="row">
        <label>Retry up to<input type="number" min={0} max={10} value={d.retry.max_retries} onChange={(e) => set({ retry: { ...d.retry, max_retries: +e.target.value } })} /></label>
        <label>times, waiting (seconds)<input type="number" min={0} value={d.retry.delay_seconds} onChange={(e) => set({ retry: { ...d.retry, delay_seconds: +e.target.value } })} /></label>
        <span className="muted small">Only unfinished targets are retried, from their checkpoints.</span></div></fieldset>
      <label>Late-start grace (seconds)<input type="number" min={0} value={d.misfire_grace_seconds} onChange={(e) => set({ misfire_grace_seconds: +e.target.value })} />
        <small className="muted">If the scheduler was down and a run is later than this, it is recorded as MISSED instead of firing late.</small></label>
      <div className="row"><button className="primary">{editing ? "Save changes" : "Create schedule"}</button><button type="button" onClick={onCancel}>Cancel</button></div>
    </form>);
}

function Triggers({ flows, envs }: { flows: FlowSummary[]; envs: Env[] }) {
  const { can } = useAuth();
  const t = useLoad(() => api<{ items: Trigger[] }>("/triggers"), []);
  const [form, setForm] = useState({ name: "", flow: "", environment: "" });
  const [open, setOpen] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [secret, setSecret] = useState<Trigger | null>(null);
  const act = async (fn: () => Promise<unknown>) => { setErr(null); try { await fn(); t.reload(); } catch (e) { setErr((e as Error).message); } };
  const base = window.location.origin;
  return (
    <section>
      <div className="row"><h2>API triggers</h2><div className="grow" />{can("schedule.manage") && <button onClick={() => setOpen(true)}>New trigger</button>}</div>
      <p className="muted small">Let an external system (CI, another application) start an integration by calling a URL with a secret token.</p>
      <ErrorBanner error={err ?? t.error} />
      {secret && (<div className="banner ok" role="status"><strong>Copy this token now — it is shown only once.</strong>
        <pre className="mono small">{secret.token}</pre>
        <pre className="mono small">{`curl -X POST ${base}${secret.url_path} -H "Authorization: Bearer ${secret.token}"`}</pre>
        <button onClick={() => navigator.clipboard?.writeText(secret.token ?? "")}>Copy token</button> <button onClick={() => setSecret(null)}>I have saved it</button></div>)}
      {open && (<form className="card form" onSubmit={(e) => { e.preventDefault(); act(async () => { const r = await api<Trigger>("/triggers", { method: "POST", body: form }); setSecret(r); setOpen(false); }); }}>
        <label>Name<input required value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} /></label>
        <label>Integration<select required value={form.flow} onChange={(e) => setForm({ ...form, flow: e.target.value })}><option value="">— select —</option>{flows.map((f) => <option key={f.code}>{f.code}</option>)}</select></label>
        <label>Environment<select required value={form.environment} onChange={(e) => setForm({ ...form, environment: e.target.value })}><option value="">— select —</option>{envs.map((x) => <option key={x.code}>{x.code}</option>)}</select></label>
        <div className="row"><button className="primary">Create trigger</button><button type="button" onClick={() => setOpen(false)}>Cancel</button></div></form>)}
      {!t.data?.items.length ? <Empty title="No API triggers" /> : (
        <table><thead><tr><th>Name</th><th>Integration</th><th>Env</th><th>Status</th><th>Last fired</th><th /></tr></thead>
          <tbody>{t.data.items.map((x) => (
            <tr key={x.id}><td>{x.name}</td><td>{x.flow}</td><td>{x.environment}</td><td><span className={`badge ${x.enabled ? "ok" : "neutral"}`}>{x.enabled ? "enabled" : "disabled"}</span></td>
              <td>{fmtTime(x.last_fired_at)}</td><td className="row">
                <button onClick={() => act(() => api(`/triggers/${x.id}/${x.enabled ? "disable" : "enable"}`, { method: "POST" }))}>{x.enabled ? "Disable" : "Enable"}</button>
                <button onClick={() => { if (window.confirm("Rotate the token? The current token stops working immediately.")) act(async () => setSecret(await api<Trigger>(`/triggers/${x.id}/rotate-token`, { method: "POST" }))); }}>Rotate token</button>
                <button className="danger-outline" onClick={() => { if (window.confirm(`Delete trigger "${x.name}"?`)) act(() => api(`/triggers/${x.id}`, { method: "DELETE" })); }}>Delete</button></td></tr>))}</tbody></table>)}
    </section>);
}

export function SchedulesPage() {
  const { can } = useAuth();
  const list = useLoad(() => api<{ items: Schedule[] }>("/schedules"), []);
  const flows = useLoad(() => api<{ items: FlowSummary[] }>("/flows"), []);
  const envs = useLoad(() => api<{ items: Env[] }>("/environments"), []);
  const [editor, setEditor] = useState<{ initial: Draft; editing: Schedule | null } | null>(null);
  const [hist, setHist] = useState<Schedule | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const manageEnvs = useMemo(() => (envs.data?.items ?? []).filter((e) => can("schedule.manage", e.code)), [envs.data, can]);

  const act = async (fn: () => Promise<unknown>, ok?: string) => { setErr(null); setNote(null); try { await fn(); if (ok) setNote(ok); list.reload(); } catch (e) { setErr((e as Error).message); list.reload(); } };
  function edit(s: Schedule) {
    const dates = (s.spec.dates as string[] | undefined) ?? [];
    setEditor({ editing: s, initial: { ...s, flow: s.flow, environment: s.environment, calMode: s.spec.dates ? "dates" : "monthly", datesText: dates.join("\n") } });
  }
  return (
    <div className="page">
      <div className="row"><h1>Schedules</h1><div className="grow" />
        {can("schedule.manage") && <button className="primary" onClick={() => setEditor({ editing: null, initial: blank(flows.data?.items[0]?.code ?? "", manageEnvs[0]?.code ?? "") })}>New schedule</button>}</div>
      <p className="muted">Runs start automatically at the times below. Overlapping runs, blackout windows and late starts are skipped and recorded in each schedule's history.</p>
      <ErrorBanner error={err ?? list.error} />
      {note && <div className="banner ok" role="status">{note}</div>}
      {editor && <Editor key={editor.editing?.id ?? "new"} {...editor} flows={flows.data?.items ?? []} envs={editor.editing ? envs.data?.items ?? [] : manageEnvs}
        onDone={() => { setEditor(null); list.reload(); }} onCancel={() => setEditor(null)} />}
      {list.loading && !list.data ? <p>Loading…</p> : !list.data?.items.length ? <Empty title="No schedules yet">{can("schedule.manage") ? "Create one to run an integration automatically." : "Ask an operator to create one."}</Empty> : (
        <table><thead><tr><th>Name</th><th>Integration</th><th>Env</th><th>Runs</th><th>Next run</th><th>Last</th><th /></tr></thead>
          <tbody>{list.data.items.map((s) => (
            <tr key={s.id}><td>{s.name}{!s.enabled && <span className="badge neutral"> paused</span>}</td><td>{s.flow}{s.version ? ` (pinned v${s.version})` : ""}</td><td>{s.environment}</td>
              <td className="small">{describe(s.kind, s.spec)}<br /><span className="muted">{s.timezone}{s.blackouts.length ? ` · ${s.blackouts.length} blackout(s)` : ""}{s.retry.max_retries ? ` · retry ×${s.retry.max_retries}` : ""}</span></td>
              <td>{s.enabled ? fmtTime(s.next_run_at) : "—"}</td><td>{s.last_outcome ? <StatusBadge status={s.last_outcome} /> : "—"}</td>
              <td><div className="row">
                {can("flow.execute", s.environment) && <button onClick={() => act(() => api(`/schedules/${s.id}/run-now`, { method: "POST" }), `Started ${s.name}.`)}>Run now</button>}
                <button onClick={() => setHist(hist?.id === s.id ? null : s)} aria-expanded={hist?.id === s.id}>History</button>
                {can("schedule.manage", s.environment) && (<>
                  <button onClick={() => edit(s)}>Edit</button>
                  <button onClick={() => act(() => api(`/schedules/${s.id}/${s.enabled ? "disable" : "enable"}`, { method: "POST" }))}>{s.enabled ? "Pause" : "Resume"}</button>
                  <button className="danger-outline" onClick={() => { if (window.confirm(`Delete schedule "${s.name}" and its history?`)) act(() => api(`/schedules/${s.id}`, { method: "DELETE" })); }}>Delete</button></>)}
              </div></td></tr>))}</tbody></table>)}
      {hist && <History s={hist} />}
      {can("schedule.manage") && <Triggers flows={flows.data?.items ?? []} envs={manageEnvs} />}
    </div>
  );
}

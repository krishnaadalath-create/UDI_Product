import { useState, type FormEvent } from "react";
import { api, type Env, type RoleCatalogue, type UserRow } from "../api";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad } from "../components/ui";

function generate(): string {
  const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789";
  const b = new Uint32Array(20); crypto.getRandomValues(b);
  return Array.from(b, (n) => chars[n % chars.length]).join("");
}

export function UsersPage() {
  const users = useLoad(() => api<{ items: UserRow[] }>("/users"), []);
  const roles = useLoad(() => api<RoleCatalogue>("/roles"), []);
  const envs = useLoad(() => api<{ items: Env[] }>("/environments"), []);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [sel, setSel] = useState<string | null>(null);
  const [showRoles, setShowRoles] = useState(false);
  const run = async (fn: () => Promise<unknown>, ok?: string) => {
    setErr(null); setMsg(null);
    try { await fn(); users.reload(); if (ok) setMsg(ok); } catch (x) { setErr((x as Error).message); }
  };
  const cur = users.data?.items.find((u) => u.id === sel) ?? null;

  return (
    <div className="page">
      <div className="row"><h1>Users and roles</h1><div className="grow" />
        <button onClick={() => setShowRoles(!showRoles)}>{showRoles ? "Hide" : "What can each role do?"}</button>
        <button className="primary" onClick={() => setCreating(true)}>New user</button></div>
      <p className="muted">A role can be granted everywhere or in one environment only. Access changes apply immediately, including to people who are signed in.</p>
      <ErrorBanner error={err ?? users.error} />
      {msg && <div className="banner ok" role="status">{msg}</div>}
      {creating && <NewUser onDone={(m) => { setCreating(false); users.reload(); setMsg(m); }} onCancel={() => setCreating(false)} setErr={setErr} />}
      {showRoles && roles.data && <RoleMatrix cat={roles.data} />}
      {users.loading && !users.data ? <p>Loading…</p> : !users.data?.items.length ? <Empty title="No users" /> : (
        <table><thead><tr><th>User</th><th>Status</th><th>Roles</th><th /></tr></thead>
          <tbody>{users.data.items.map((u) => (
            <tr key={u.id}>
              <td>{u.display_name || u.email}{u.display_name && <><br /><span className="muted small">{u.email}</span></>}{u.me && <span className="badge neutral"> you</span>}</td>
              <td>{u.is_active ? <StatusBadge status="ACTIVE" /> : <span className="badge bad">DISABLED</span>}{u.locked && <span className="badge warn" style={{ marginLeft: 6 }}>LOCKED</span>}</td>
              <td>{u.roles.length ? u.roles.map((r) => (
                <span key={r.assignment_id} className="badge neutral" style={{ marginRight: 6 }}>{r.role}{r.environment ? ` · ${r.environment}` : " · all environments"}</span>)) : <span className="muted small">no access</span>}</td>
              <td><button onClick={() => setSel(sel === u.id ? null : u.id)} aria-expanded={sel === u.id}>Manage</button></td></tr>))}</tbody></table>)}
      {cur && (
        <section className="card" aria-label={`Manage ${cur.email}`}>
          <h2>{cur.email}</h2>
          <p className="small muted">Created {fmtTime(cur.created_at)}{!cur.can_sign_in_with_password && " · no password sign-in"}</p>
          <h3>Roles</h3>
          {cur.roles.length === 0 ? <p className="muted">No roles: this person can sign in but cannot do anything.</p> : (
            <ul>{cur.roles.map((r) => (
              <li key={r.assignment_id}>{r.role} — {r.environment ?? "all environments"}{" "}
                <button className="danger-outline" aria-label={`Remove ${r.role} ${r.environment ?? "all"}`}
                  onClick={() => run(() => api(`/users/${cur.id}/roles/${r.assignment_id}`, { method: "DELETE" }), "Role removed.")}>Remove</button></li>))}</ul>)}
          <AddRole user={cur} roles={roles.data?.items.map((r) => r.name) ?? []} envs={envs.data?.items ?? []} run={run} />
          <h3>Account</h3>
          <div className="row">
            <Rename user={cur} run={run} />
            {cur.is_active
              ? <button className="danger-outline" onClick={() => { if (window.confirm(`Disable ${cur.email}? They are signed out immediately.`)) run(() => api(`/users/${cur.id}/deactivate`, { method: "POST" }), "User disabled.").then(() => undefined); }}>Disable</button>
              : <button onClick={() => run(() => api(`/users/${cur.id}/activate`, { method: "POST" }), "User enabled.")}>Enable</button>}
          </div>
          <ResetPassword user={cur} run={run} />
          <div className="row">
            {cur.locked && <button onClick={() => run(() => api(`/users/${cur.id}/unlock`, { method: "POST" }), `${cur.email} unlocked.`)}>Unlock account</button>}
            <span className="small muted">{cur.active_sessions} active session{cur.active_sessions === 1 ? "" : "s"}</span>
            {cur.active_sessions > 0 && !cur.me && <button className="danger-outline" onClick={() => { if (window.confirm(`Sign ${cur.email} out everywhere?`)) run(() => api(`/users/${cur.id}/sessions/revoke`, { method: "POST" }), "Sessions ended."); }}>Sign out everywhere</button>}
          </div>
        </section>)}
    </div>
  );
}

function AddRole({ user, roles, envs, run }: { user: UserRow; roles: string[]; envs: Env[]; run: (f: () => Promise<unknown>, ok?: string) => Promise<void> }) {
  const [role, setRole] = useState(""); const [env, setEnv] = useState("");
  return (
    <form className="row" onSubmit={(e) => { e.preventDefault(); run(() => api(`/users/${user.id}/roles`, { method: "POST", body: { role, environment: env || null } }), `${role} granted.`); }}>
      <label className="inline">Grant role<select required value={role} onChange={(e) => setRole(e.target.value)}><option value="">—</option>{roles.map((r) => <option key={r}>{r}</option>)}</select></label>
      <label className="inline">Environment<select value={env} onChange={(e) => setEnv(e.target.value)}><option value="">all environments</option>{envs.map((x) => <option key={x.code}>{x.code}</option>)}</select></label>
      <button className="primary">Grant</button>
    </form>
  );
}

function Rename({ user, run }: { user: UserRow; run: (f: () => Promise<unknown>, ok?: string) => Promise<void> }) {
  const [name, setName] = useState(user.display_name);
  return (
    <form className="row" onSubmit={(e) => { e.preventDefault(); run(() => api(`/users/${user.id}`, { method: "PATCH", body: { display_name: name } }), "Name saved."); }}>
      <label className="inline">Display name<input value={name} maxLength={200} onChange={(e) => setName(e.target.value)} /></label><button>Save name</button>
    </form>
  );
}

function ResetPassword({ user, run }: { user: UserRow; run: (f: () => Promise<unknown>, ok?: string) => Promise<void> }) {
  const [pw, setPw] = useState("");
  return (
    <form className="row" onSubmit={(e) => { e.preventDefault(); run(() => api(`/users/${user.id}/password`, { method: "POST", body: { password: pw } }), `Password set for ${user.email}. Tell them privately; their current sessions have ended.`).then(() => setPw("")); }}>
      <label className="inline">New password<input type="text" autoComplete="off" required minLength={12} value={pw} onChange={(e) => setPw(e.target.value)} /></label>
      <button type="button" onClick={() => setPw(generate())}>Generate</button><button className="primary">Set password</button>
    </form>
  );
}

function NewUser({ onDone, onCancel, setErr }: { onDone: (m: string) => void; onCancel: () => void; setErr: (s: string | null) => void }) {
  const [email, setEmail] = useState(""); const [name, setName] = useState(""); const [pw, setPw] = useState(generate());
  async function submit(e: FormEvent) {
    e.preventDefault(); setErr(null);
    try { await api("/users", { method: "POST", body: { email, display_name: name, password: pw } }); onDone(`Created ${email}. Give them the password privately — it is not shown again. They have no access until you grant a role.`); }
    catch (x) { setErr((x as Error).message); }
  }
  return (
    <form className="card form" onSubmit={submit} aria-label="New user">
      <h2>New user</h2>
      <label>Email<input type="email" required value={email} onChange={(e) => setEmail(e.target.value)} /></label>
      <label>Display name<input value={name} onChange={(e) => setName(e.target.value)} /></label>
      <label>Initial password (12+ characters)<input type="text" autoComplete="off" required minLength={12} value={pw} onChange={(e) => setPw(e.target.value)} /></label>
      <p className="small muted">The person should change it after first sign-in (Account page).</p>
      <div className="row"><button className="primary">Create user</button><button type="button" onClick={onCancel}>Cancel</button></div>
    </form>
  );
}

function RoleMatrix({ cat }: { cat: RoleCatalogue }) {
  return (
    <section className="card" aria-label="Role permissions">
      <p className="small muted">These built-in roles are fixed for every organisation; they cannot be edited here.</p>
      <table className="small"><thead><tr><th>Permission</th>{cat.items.map((r) => <th key={r.name}>{r.name}</th>)}</tr></thead>
        <tbody>{cat.permissions.map((p) => (
          <tr key={p.code}><td><span className="mono">{p.code}</span><br /><span className="muted">{p.description}</span></td>
            {cat.items.map((r) => <td key={r.name} aria-label={`${r.name} ${r.permissions.includes(p.code) ? "has" : "lacks"} ${p.code}`}>{r.permissions.includes(p.code) ? "✓" : ""}</td>)}</tr>))}</tbody></table>
    </section>
  );
}

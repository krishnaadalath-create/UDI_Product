import { useState, type FormEvent } from "react";
import { api, setToken, type SessionRow } from "../api";
import { useAuth } from "../auth";
import { ErrorBanner, fmtTime, useLoad } from "../components/ui";

export function AccountPage() {
  const { me } = useAuth();
  const [cur, setCur] = useState(""); const [next, setNext] = useState(""); const [again, setAgain] = useState("");
  const [err, setErr] = useState<string | null>(null); const [ok, setOk] = useState(false);
  const sessions = useLoad(() => api<{ items: SessionRow[] }>("/auth/sessions"), []);
  async function submit(e: FormEvent) {
    e.preventDefault(); setErr(null); setOk(false);
    if (next !== again) { setErr("The two new passwords do not match."); return; }
    try {
      const r = await api<{ access_token: string }>("/auth/change-password", { method: "POST", body: { current_password: cur, new_password: next } });
      setToken(r.access_token); setCur(""); setNext(""); setAgain(""); setOk(true);  // other sessions end; this one continues
    } catch (x) { setErr((x as Error).message); }
  }
  return (
    <div className="page">
      <h1>Account</h1>
      <p>{me?.email}<br /><span className="muted small">{me?.roles.map((r) => `${r.role}${r.environment ? ` (${r.environment})` : ""}`).join(", ") || "no roles"}</span></p>
      <form className="card form" onSubmit={submit} aria-label="Change password">
        <h2>Change password</h2>
        <ErrorBanner error={err} />
        {ok && <div className="banner ok" role="status">Password changed. Your other sessions have been signed out.</div>}
        <label>Current password<input type="password" autoComplete="current-password" required value={cur} onChange={(e) => setCur(e.target.value)} /></label>
        <label>New password (12+ characters)<input type="password" autoComplete="new-password" required minLength={12} value={next} onChange={(e) => setNext(e.target.value)} /></label>
        <label>Repeat new password<input type="password" autoComplete="new-password" required value={again} onChange={(e) => setAgain(e.target.value)} /></label>
        <button className="primary">Change password</button>
      </form>
      <section className="card" aria-label="Active sessions">
        <div className="row"><h2>Where you are signed in</h2><div className="grow" />
          {(sessions.data?.items.length ?? 0) > 1 && <button className="danger-outline" onClick={() => api("/auth/sessions/revoke-others", { method: "POST" }).then(sessions.reload).catch((x) => setErr((x as Error).message))}>Sign out everywhere else</button>}</div>
        <table className="small"><thead><tr><th>Started</th><th>Last active</th><th>From</th><th>Method</th><th /></tr></thead>
          <tbody>{sessions.data?.items.map((s) => (
            <tr key={s.id}><td>{fmtTime(s.created_at)}</td><td>{fmtTime(s.last_seen_at)}</td><td>{s.ip}<br /><span className="muted">{s.user_agent.slice(0, 60)}</span></td><td>{s.method}</td>
              <td>{s.current ? <span className="badge ok">THIS DEVICE</span> : <button onClick={() => api(`/auth/sessions/${s.id}`, { method: "DELETE" }).then(sessions.reload).catch((x) => setErr((x as Error).message))}>Sign out</button>}</td></tr>))}</tbody></table>
      </section>
    </div>
  );
}

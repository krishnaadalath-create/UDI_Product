import { useState } from "react";
import { Link } from "react-router-dom";
import { api, type LicenceHistoryItem, type LicenceInfo } from "../api";
import { Empty, ErrorBanner, StatusBadge, fmtTime, useLoad } from "../components/ui";

const TONE: Record<string, string> = { ACTIVE: "ok", GRACE: "warn", EXPIRED: "bad", INVALID: "bad", UNLICENSED: "bad", NOT_YET_VALID: "warn" };
const EXPLAIN: Record<string, string> = {
  UNLICENSED: "No licence is installed. Running integrations, deploying, and adding environments, connections or users are blocked until one is installed.",
  INVALID: "The installed licence does not verify. Install a valid licence for this organisation.",
  EXPIRED: "The licence has expired. Running integrations, deploying, and adding environments, connections or users are blocked until a renewal is installed.",
  NOT_YET_VALID: "The licence is not valid yet.",
  GRACE: "The licence period has ended and you are in the grace period. Everything still works; install a renewal before it ends.",
};

/** Slim banner shown on every page when the licence needs attention (or enforcement is switched off). */
export function LicenceBanner({ info }: { info: LicenceInfo | null }) {
  if (!info) return null;
  if (!info.enforcement) return <div className="banner warn-banner" data-testid="lic-banner">Licence enforcement is switched OFF on this installation (development only).</div>;
  if (info.state === "ACTIVE" && (info.days_remaining ?? 999) > 30) return null;
  const bad = info.state !== "ACTIVE" && info.state !== "GRACE";
  return (
    <div className={`banner ${bad ? "bad" : "warn-banner"}`} role={bad ? "alert" : undefined} data-testid="lic-banner">
      {info.state === "ACTIVE" ? `The licence expires in ${info.days_remaining} day(s).` : EXPLAIN[info.state]} <Link to="/licence">Licence details</Link>
    </div>
  );
}

function Limit({ label, used, max, testid }: { label: string; used: number; max: number; testid: string }) {
  const over = used > max, full = used >= max;
  return <div className="card stat" data-testid={testid}><div className="muted small">{label}</div>
    <strong className={over ? "err" : ""}>{used} / {max}</strong><div className="muted small">{over ? "over the licence" : full ? "at the limit" : "within the licence"}</div></div>;
}

export function LicencePage() {
  const { data, error, loading, reload } = useLoad(() => api<LicenceInfo>("/licence"), []);
  const hist = useLoad(() => (data?.can_manage ? api<{ items: LicenceHistoryItem[] }>("/licence/history") : Promise.resolve({ items: [] })), [data?.can_manage]);
  const [text, setText] = useState(""); const [busy, setBusy] = useState(false); const [err, setErr] = useState<string | null>(null); const [ok, setOk] = useState<string | null>(null);

  async function install() {
    setBusy(true); setErr(null); setOk(null);
    try { const r = await api<LicenceInfo>("/licence", { method: "POST", body: { artifact: text.trim() } });
      setOk(`Installed ${r.licence?.licence_id} (${r.state}).`); setText(""); reload(); hist.reload();
      window.dispatchEvent(new Event("licence-changed"));
    } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  async function file(f: File | undefined) { if (f) setText(await f.text()); }

  const l = data?.licence;
  return (
    <div className="page">
      <div className="row"><h1>Licence</h1><div className="grow" /><button onClick={() => { reload(); hist.reload(); }}>Refresh</button></div>
      <ErrorBanner error={error} />
      {loading && !data ? <p>Loading…</p> : data && (<>
        <div className="row" style={{ gap: 12 }}>
          <span className={`badge ${TONE[data.state] ?? "neutral"}`} data-testid="lic-state">{data.state.replaceAll("_", " ")}</span>
          {!data.enforcement && <span className="badge warn">enforcement off</span>}
          {data.days_remaining !== null && <span className="muted">{data.days_remaining} day(s) remaining</span>}
        </div>
        {data.state !== "ACTIVE" && <p className={data.state === "GRACE" || data.state === "NOT_YET_VALID" ? "" : "err"} data-testid="lic-explain">{EXPLAIN[data.state]}{data.problem ? ` (${data.problem})` : ""}</p>}

        {l ? (<>
          <table data-testid="lic-details"><tbody>
            <tr><th>Licence id</th><td className="mono">{l.licence_id}</td></tr>
            <tr><th>Licensed to</th><td>{l.licensee} <span className="muted small">(organisation {l.org_code})</span></td></tr>
            <tr><th>Licensed domain(s)</th><td>{l.domains.includes("*") ? "any domain" : l.domains.join(", ")}</td></tr>
            <tr><th>Valid</th><td>{fmtTime(l.not_before)} → {fmtTime(l.not_after)}{l.grace_days ? ` (+${l.grace_days} day grace)` : ""}</td></tr>
            <tr><th>Connectors</th><td>{l.connectors.includes("*") ? "all connectors" : l.connectors.join(", ")}</td></tr>
            <tr><th>Signed by key</th><td className="mono small">{l.key_id}</td></tr>
          </tbody></table>
          <h2>Usage against the licence</h2>
          <div className="row" style={{ flexWrap: "wrap" }}>
            <Limit testid="lic-env" label="Environments" used={data.usage.environments} max={l.max_environments} />
            <Limit testid="lic-slots" label="Concurrent executions (worker capacity)" used={data.usage.worker_slots} max={l.worker_capacity} />
          </div>
          <div className="muted small">Worker capacity counts executions that are queued or running; the licence does not limit how many worker processes you start{data.usage.workers_alive !== null ? ` (${data.usage.workers_alive} alive now)` : ""}.</div>
          {data.usage.connectors_outside_licence.length > 0 && <div className="banner bad" data-testid="lic-outside">Connections exist for connector types this licence does not include: {data.usage.connectors_outside_licence.join(", ")}. They cannot run.</div>}
          {(Array.isArray(data.usage.users_outside_domain) ? data.usage.users_outside_domain.length : data.usage.users_outside_domain) > 0 &&
            <div className="banner warn-banner" data-testid="lic-users">{Array.isArray(data.usage.users_outside_domain) ? `Active users outside the licensed domain: ${data.usage.users_outside_domain.join(", ")}` : `${data.usage.users_outside_domain} active user(s) are outside the licensed domain`}. Existing users keep working; new users must be inside it.</div>}
        </>) : <Empty title="No usable licence">Ask EdvenswaTech for a licence for this organisation, then install it below.</Empty>}

        {data.can_manage ? (<>
          <h2>Install a licence</h2>
          <div className="muted small">Paste the licence text or choose the file you received. It is verified offline against the vendor key(s) this installation trusts ({data.trusted_keys} configured); nothing is sent anywhere.</div>
          <textarea aria-label="Licence text" rows={4} style={{ width: "100%", fontFamily: "monospace" }} value={text} onChange={(e) => setText(e.target.value)} placeholder="UDI-LIC1.…" />
          <div className="row">
            <label className="button">Choose file<input type="file" aria-label="Licence file" hidden onChange={(e) => file(e.target.files?.[0])} /></label>
            <button className="primary" disabled={busy || text.trim().length < 20} onClick={install}>{busy ? "Verifying…" : "Install licence"}</button>
          </div>
          <ErrorBanner error={err} />{ok && <div className="banner ok" role="status">{ok}</div>}
          <h2>History</h2>
          {!hist.data?.items.length ? <p className="muted">Nothing installed yet.</p> : (
            <table data-testid="lic-history"><thead><tr><th>Licence</th><th>Licensee</th><th>Installed</th><th>By</th><th>Until</th><th>Now</th></tr></thead>
              <tbody>{hist.data.items.map((h) => <tr key={h.licence_id}><td>{h.licence_id}{h.current ? " (current)" : ""}</td><td>{h.licensee ?? "—"}</td><td>{fmtTime(h.installed_at)}</td>
                <td>{h.installed_by}</td><td>{fmtTime(h.not_after)}</td><td><StatusBadge status={h.state} /></td></tr>)}</tbody></table>)}
        </>) : <div className="muted small">Only users with the licence.manage permission can install a licence.</div>}
      </>)}
    </div>
  );
}

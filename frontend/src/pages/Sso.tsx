import { useState, type FormEvent } from "react";
import { api, type RoleCatalogue, type SsoProviderRow } from "../api";
import { Empty, ErrorBanner, useLoad } from "../components/ui";

const lines = (s: string) => s.split(/[\n,]/).map((x) => x.trim()).filter(Boolean);

export function SsoPage() {
  const list = useLoad(() => api<{ items: SsoProviderRow[] }>("/sso/providers"), []);
  const roles = useLoad(() => api<RoleCatalogue>("/roles"), []);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const run = async (fn: () => Promise<unknown>, ok?: string) => {
    setErr(null); setMsg(null);
    try { await fn(); list.reload(); if (ok) setMsg(ok); } catch (x) { setErr((x as Error).message); }
  };
  // Roles an identity provider may assign automatically: never one that can administer users or sign-in (the server refuses those too).
  const assignable = roles.data?.items.filter((r) => !r.permissions.includes("user.manage") && !r.permissions.includes("sso.manage")).map((r) => r.name) ?? [];
  return (
    <div className="page">
      <div className="row"><h1>Single sign-on</h1><div className="grow" /><button className="primary" onClick={() => setCreating(true)}>Add provider</button></div>
      <p className="muted">People sign in at your company's identity provider (OpenID Connect or SAML 2.0). UDI never sees their password. A provider is off until you enable it; administrators can always
        use a password as a safeguard if a provider breaks.</p>
      <ErrorBanner error={err ?? list.error} />
      {msg && <div className="banner ok" role="status">{msg}</div>}
      {creating && <NewProvider assignable={assignable} onDone={() => { setCreating(false); list.reload(); setMsg("Provider added. Register the addresses shown below at your identity provider, then test and enable it."); }}
        onCancel={() => setCreating(false)} setErr={setErr} />}
      {list.loading && !list.data ? <p>Loading…</p> : !list.data?.items.length ? <Empty title="No identity providers">Add one to let people sign in with their company account.</Empty> : (
        list.data.items.map((p) => <Provider key={p.id} p={p} run={run} />))}
    </div>
  );
}

function Provider({ p, run }: { p: SsoProviderRow; run: (f: () => Promise<unknown>, ok?: string) => Promise<void> }) {
  const [test, setTest] = useState<string | null>(null);
  const copy = (label: string, v: string) => <tr><td>{label}</td><td className="mono small">{v}</td></tr>;
  return (
    <section className="card" aria-label={`Provider ${p.name}`}>
      <div className="row"><h2>{p.name}</h2><span className="badge neutral">{p.kind === "oidc" ? "OpenID Connect" : "SAML 2.0"}</span>
        <span className={`badge ${p.enabled ? "ok" : "neutral"}`}>{p.enabled ? "ENABLED" : "OFF"}</span>{p.enforce && <span className="badge warn">REQUIRED</span>}</div>
      <p className="small muted">{p.kind === "oidc" ? `Issuer ${p.issuer} · client ${p.client_id} · secret ${p.has_client_secret ? "stored" : "none"}` : `Provider ${p.idp_entity_id} · ${p.idp_certificates} signing certificate(s)`}
        {" · "}domains: {p.allowed_domains.join(", ") || "any"} · new users: {p.jit_provisioning ? `created automatically as ${p.default_role}` : "must already exist"}</p>
      <table className="small"><tbody>
        {p.kind === "oidc" ? copy("Redirect URI to register", p.redirect_uri) : <>{copy("ACS URL to register", p.acs_url)}{copy("Service provider entity id", p.sp_entity_id)}{copy("Metadata", p.metadata_url)}</>}
      </tbody></table>
      {test && <div className="banner" role="status">{test}</div>}
      <div className="row">
        <button onClick={async () => { try { const r = await api<{ ok: boolean; message: string }>(`/sso/providers/${p.id}/test`, { method: "POST" }); setTest(`${r.ok ? "OK" : "Problem"}: ${r.message}`); } catch (x) { setTest((x as Error).message); } }}>Test configuration</button>
        {p.enabled
          ? <button onClick={() => run(() => api(`/sso/providers/${p.id}`, { method: "PATCH", body: { enabled: false, enforce: false } }), "Provider turned off.")}>Turn off</button>
          : <button className="primary" onClick={() => run(() => api(`/sso/providers/${p.id}`, { method: "PATCH", body: { enabled: true } }), "Provider enabled: it now appears on the sign-in page.")}>Enable</button>}
        {p.enabled && (p.enforce
          ? <button onClick={() => run(() => api(`/sso/providers/${p.id}`, { method: "PATCH", body: { enforce: false } }), "Password sign-in allowed again.")}>Allow passwords again</button>
          : <button onClick={() => { if (window.confirm("Require single sign-on? Password sign-in will be refused for everyone except administrators.")) run(() => api(`/sso/providers/${p.id}`, { method: "PATCH", body: { enforce: true } }), "Single sign-on is now required."); }}>Require single sign-on</button>)}
        <button className="danger-outline" onClick={() => { if (window.confirm(`Delete ${p.name}? People linked through it can no longer sign in this way.`)) run(() => api(`/sso/providers/${p.id}`, { method: "DELETE" }), "Provider deleted."); }}>Delete</button>
      </div>
    </section>
  );
}

function NewProvider({ assignable, onDone, onCancel, setErr }: { assignable: string[]; onDone: () => void; onCancel: () => void; setErr: (s: string | null) => void }) {
  const [kind, setKind] = useState<"oidc" | "saml">("oidc");
  const [f, setF] = useState({ name: "", issuer: "", client_id: "", client_secret: "", idp_entity_id: "", idp_sso_url: "", cert: "", domains: "", jit: false, role: "", group_claim: "", map: "" });
  const set = (k: string, v: string | boolean) => setF({ ...f, [k]: v });
  async function submit(e: FormEvent) {
    e.preventDefault(); setErr(null);
    const group_role_map: Record<string, string> = {};
    for (const l of lines(f.map)) { const [g, r] = l.split("=").map((x) => x.trim()); if (g && r) group_role_map[g] = r; }
    try {
      await api("/sso/providers", { method: "POST", body: {
        name: f.name, kind, allowed_domains: lines(f.domains), jit_provisioning: f.jit, default_role: f.jit ? f.role : "", group_claim: f.group_claim, group_role_map,
        ...(kind === "oidc" ? { issuer: f.issuer, client_id: f.client_id, client_secret: f.client_secret || null }
          : { idp_entity_id: f.idp_entity_id, idp_sso_url: f.idp_sso_url, idp_certificates: f.cert.trim() ? [f.cert.trim()] : [] }) } });
      onDone();
    } catch (x) { setErr((x as Error).message); }
  }
  return (
    <form className="card form" onSubmit={submit} aria-label="New identity provider">
      <h2>Add identity provider</h2>
      <label>Name shown on the sign-in button<input required value={f.name} onChange={(e) => set("name", e.target.value)} placeholder="Company account" /></label>
      <label>Protocol<select value={kind} onChange={(e) => setKind(e.target.value as "oidc" | "saml")}><option value="oidc">OpenID Connect</option><option value="saml">SAML 2.0</option></select></label>
      {kind === "oidc" ? <>
        <label>Issuer URL<input required value={f.issuer} onChange={(e) => set("issuer", e.target.value)} placeholder="https://login.example.com" /></label>
        <label>Client id<input required value={f.client_id} onChange={(e) => set("client_id", e.target.value)} /></label>
        <label>Client secret (stored encrypted; never shown again)<input type="password" autoComplete="off" value={f.client_secret} onChange={(e) => set("client_secret", e.target.value)} /></label>
      </> : <>
        <label>Identity provider entity id<input required value={f.idp_entity_id} onChange={(e) => set("idp_entity_id", e.target.value)} /></label>
        <label>Sign-on URL<input required value={f.idp_sso_url} onChange={(e) => set("idp_sso_url", e.target.value)} placeholder="https://idp.example.com/sso" /></label>
        <label>Signing certificate (PEM)<textarea required rows={5} value={f.cert} onChange={(e) => set("cert", e.target.value)} placeholder="-----BEGIN CERTIFICATE-----" /></label>
      </>}
      <label>Allowed e-mail domains (one per line; empty = any)<textarea rows={2} value={f.domains} onChange={(e) => set("domains", e.target.value)} placeholder="example.com" /></label>
      <label className="check"><input type="checkbox" checked={f.jit} onChange={(e) => set("jit", e.target.checked)} /> Create accounts automatically on first sign-in</label>
      {f.jit && <>
        <label>Role for new people<select required value={f.role} onChange={(e) => set("role", e.target.value)}><option value="">—</option>{assignable.map((r) => <option key={r}>{r}</option>)}</select></label>
        <label>Group claim name (optional)<input value={f.group_claim} onChange={(e) => set("group_claim", e.target.value)} placeholder="groups" /></label>
        <label>Group to role (one per line: group = role)<textarea rows={2} value={f.map} onChange={(e) => set("map", e.target.value)} placeholder="ops = Operator" /></label>
        <p className="small muted">Administrator roles cannot be assigned this way; grant those yourself on the Users page.</p>
      </>}
      <div className="row"><button className="primary">Add provider</button><button type="button" onClick={onCancel}>Cancel</button></div>
    </form>
  );
}

import { useEffect, useRef, useState, type FormEvent } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { useAuth } from "../auth";
import { ErrorBanner } from "../components/ui";

// Short, fixed reasons from the server. Deliberately vague where detail would help an attacker; the audit log has the specifics for administrators.
const SSO_ERRORS: Record<string, string> = {
  state_invalid: "That sign-in link was not valid, was already used, or has expired. Please start again.",
  token_invalid: "The identity provider's answer could not be verified.",
  token_failed: "The identity provider did not complete the sign-in.",
  idp_error: "The identity provider reported a problem.", idp_unreachable: "The identity provider could not be reached.",
  idp_denied: "Sign-in was cancelled or denied at the identity provider.", saml_invalid: "The identity provider's response could not be verified.",
  unverified_email: "Your e-mail address is not verified at the identity provider.", no_email: "The identity provider did not share an e-mail address.",
  domain_not_allowed: "Your e-mail domain is not allowed to sign in this way.",
  no_account: "There is no UDI account for you yet. Ask an administrator.", account_disabled: "Your account is disabled.",
  identity_conflict: "That account is already linked to a different person at the identity provider.", licence: "The licence does not allow another user.",
  exchange_invalid: "That sign-in link was already used or has expired. Please start again.",
};

export function LoginPage() {
  const { login } = useAuth();
  const [params] = useSearchParams();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [providers, setProviders] = useState<{ id: string; name: string; kind: string }[]>([]);
  const ssoErr = params.get("sso_error");
  useEffect(() => { api<{ items: { id: string; name: string; kind: string }[] }>("/auth/sso/providers").then((r) => setProviders(r.items)).catch(() => undefined); }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true); setError(null);
    try { await login(email, password); } catch (err) { setError((err as Error).message); } finally { setBusy(false); }
  }
  return (
    <div className="center">
      <form className="card login" onSubmit={submit}>
        <h1>Universal Data Integrator</h1>
        <p className="muted">Sign in to continue</p>
        <ErrorBanner error={error ?? (ssoErr ? (SSO_ERRORS[ssoErr] ?? "Single sign-on failed.") : null)} />
        {providers.length > 0 && (
          <div className="sso-buttons" role="group" aria-label="Single sign-on">
            {providers.map((p) => (
              // A full-page navigation (not fetch): the identity provider takes over the browser, then returns to /login/sso.
              <a key={p.id} className="button" href={`/api/v1/auth/sso/${p.id}/start`}>Sign in with {p.name}</a>))}
            <div className="muted small" style={{ textAlign: "center" }}>or with a password</div>
          </div>)}
        <label>Email<input type="email" value={email} onChange={(e) => setEmail(e.target.value)} required autoFocus autoComplete="username" /></label>
        <label>Password<input type="password" value={password} onChange={(e) => setPassword(e.target.value)} required autoComplete="current-password" /></label>
        <button className="primary" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
      </form>
    </div>
  );
}

/** Landing page after single sign-on: trades the one-time code in the URL for a session token. The token itself is never in a URL. */
export function SsoLanding() {
  const { loginWithToken } = useAuth();
  const [params] = useSearchParams();
  const nav = useNavigate();
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);  // React StrictMode runs effects twice in development; the code is single-use
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const code = params.get("code") ?? "";
    api<{ access_token: string; return_to: string }>("/auth/sso/exchange", { method: "POST", body: { code } })
      .then(async (r) => { window.history.replaceState(null, "", "/login/sso"); await loginWithToken(r.access_token); nav(r.return_to || "/", { replace: true }); })
      .catch(() => setError(SSO_ERRORS.exchange_invalid));
  }, [params, loginWithToken, nav]);
  return (
    <div className="center">
      <div className="card login">
        <h1>Universal Data Integrator</h1>
        {error ? <><ErrorBanner error={error} /><a href="/login">Back to sign in</a></> : <p className="muted" role="status">Completing sign-in…</p>}
      </div>
    </div>
  );
}

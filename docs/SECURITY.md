# Security

What UDI does to protect people, data and credentials, how each protection was **tested**, and what was **not** (or cannot be) tested here. Decision numbers refer to
`ARCHITECTURE_DECISIONS.md`.

## Sign-in and sessions (decisions #83-84)

| Protection | How it works | Verified by |
|---|---|---|
| Server-side sessions | Every token carries a session id (`jti`). A request is accepted only while that session exists, is not revoked and has not expired. Sign-out, "sign out everywhere", administrator revocation, deactivation, password change and password reset all end sessions **immediately** (the same token stops working on the next request). Tokens from before this feature (no session id) are refused: **everyone signs in again once after upgrading.** | `test_security_hardening.py`; real Chrome: sign out then replay the old token -> 401 |
| Lockout | 5 consecutive wrong passwords lock the account for 15 minutes (`UDI_LOCKOUT_THRESHOLD`, `UDI_LOCKOUT_MINUTES`). A locked, inactive, unknown or wrongly-keyed account all return the **same** 401 (nothing to enumerate). Administrators can unlock. Failures are audited against the account's organisation. A per-address/account rate limit (`UDI_LOGIN_ATTEMPTS_PER_MINUTE`, default 5) applies in front of it. | tests + Chrome (correct password while locked gives the same message as a wrong one) |
| Password policy | 12+ characters; refuses common passwords, repeated characters, keyboard/alphabet runs, and the person's own name or e-mail name. No composition rules (they reduce quality). Applied on create, reset, change and the bootstrap administrator. | `test_security_hardening.py` |
| Hashing | scrypt, per-password salt, constant-time compare; a dummy hash is verified for unknown users (similar timing). | earlier slices |
| Credentials only in the `Authorization` header | Cookies and query strings are never accepted as credentials (so there is nothing for a browser to attach automatically). | test |
| Session list | Users see their own sessions (address, browser, method) and can end any of them; administrators can see/revoke anyone's. | tests + Chrome |

## Single sign-on (decisions #85-90)

OpenID Connect (authorization code with PKCE) and SAML 2.0 (SP-initiated, HTTP-POST). Administered at **Single sign-on** (`sso.manage`, which Administrators hold).

Controls that apply to both:

* **Login CSRF / fixation:** the `state` (or SAML `RelayState`) is unguessable, expires in 10 minutes, is **single use**, and is **bound to the browser that started the sign-in** by an
  HttpOnly cookie (`SameSite=None; Secure` over https so the identity provider's POST carries it; `Lax` over plain http for development). A response arriving in another browser, a second
  time, or late is refused, and a refused attempt still spends the state.
* **The session token never appears in a URL.** After sign-in the browser is redirected with a one-time code (valid 60 s, once) which the page exchanges for the token with a `POST`.
* `return_to` can only be a path on this site (absolute URLs, `//host`, backslashes and `javascript:` collapse to `/`).
* **All back-channel HTTP** (discovery, JWKS, token) goes through the same SSRF guard as webhooks (`check_url`; private/loopback destinations refused unless an operator opts in) with no redirects, size and time limits.
* **Accounts are matched by the provider's stable subject, not by e-mail.** First sign-in links an existing, active user of the same organisation by a *verified* e-mail inside the provider's allowed domains (or, if enabled, creates the user). A user already linked to a different subject at the same provider is refused (`identity_conflict`: address re-use cannot take over an account). Users of another organisation are never linked.
* **Automatic account creation is off by default,** needs allowed domains and a default role, and **cannot grant any role that holds `user.manage` or `sso.manage`**: an identity provider can never mint administrators (group mappings obey the same rule, checked at configuration time and used only when the account is created).
* **Enforcement** ("require single sign-on") refuses password sign-in with `403 SSO_REQUIRED` only after a *correct* password (so it never confirms an account exists), and never for holders of global `user.manage`: **break-glass administrators can always sign in with a password** to repair a broken provider.
* The OIDC client secret is stored in the secrets store, is write-only (the API returns only `has_client_secret`), and appears in no audit row, log or response (tested, including a scan of the database and page source).
* Failures are audited (`auth.sso_failed` with a fixed reason code); the browser only ever sees the fixed code.

OIDC specifics: exact `iss` match (also for the discovery document), `aud`, `azp` (when several audiences), `exp`/`iat` with 60 s skew, `nonce`, PKCE S256, required `sub`. Only asymmetric
algorithms are accepted (RS/PS/ES families): `none` and HMAC "algorithm confusion" are refused. Signing keys come from the provider's JWKS (cached, re-fetched once on an unknown key id).

SAML specifics: the XML signature is verified with `signxml` against the configured certificate(s) (several allowed for rotation); **only data from the element that was actually signed is used** (signature wrapping), exactly one signature, **SHA-1 refused**, DTD/entities refused before parsing, encrypted assertions refused, a response must answer **our** request (`InResponseTo`; IdP-initiated responses are refused), `Destination`, `Recipient`, `Audience`, issuer, validity window, status; each assertion id is accepted once (replay table).

Verified by: `test_sso_oidc.py` (32 tests, against a configurable mock identity provider with tamper modes: wrong nonce/audience/issuer, expired, `alg=none`, HS256-with-public-key, wrong signing key, missing subject, replayed or foreign state, expired state/code, mismatched discovery issuer, loopback issuer, enforcement, JIT limits), `test_sso_saml.py` (25 tests with responses built and signed by `signxml`: unsigned, wrong key, SHA-1, tampered after signing, signature wrapping, encrypted, DTD, wrong audience/recipient/issuer/destination, expired, not yet valid, unsolicited, replay, another browser), and real Chrome through the Vite proxy (`frontend/e2e/security_orchestrator.py`).

**What this does NOT prove:** the identity providers above were written by us, so these tests show we implement the standards as we read them and refuse each tampering we thought of. **No test was run against a real Okta/Entra ID/Keycloak/ADFS/Google tenant,** and SAML was tested at API level only (no browser). Expect to adjust claim names (`email`, `groups`), clock skew or NameID format when connecting the first real provider. Signed AuthnRequests, single logout, encrypted assertions and IdP-initiated SAML are **not** supported.

## Browser protections (decision #91)

* **Cross-site requests:** UDI authenticates with a bearer token in a header, never a cookie, so a forged cross-site request cannot carry credentials (the classic CSRF premise does not apply). As defence in depth, state-changing requests (`POST/PUT/PATCH/DELETE`) whose `Origin` is not the request's own host, `UDI_ALLOWED_ORIGINS` or the public URL are refused (`403 CSRF_ORIGIN`; `Origin: null` refused; requests without an Origin, i.e. agents, scripts and curl, pass). The SAML assertion consumer is the one deliberate exception (the identity provider's page posts to it) and is protected by the signed response + browser-bound state instead.
  **Deployment consequence:** a reverse proxy must pass the browser's `Host` header through (or set `UDI_TRUST_PROXY=1` and send `X-Forwarded-Host`). The Vite development proxy now does (`changeOrigin: false`); with the previous setting the backend correctly refused the proxied requests.
* **Headers on every response:** `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, `Cross-Origin-Opener-Policy`/`-Resource-Policy: same-origin`; API responses add `Cache-Control: no-store` and a `default-src 'none'` CSP; `Strict-Transport-Security` when `UDI_HSTS=1` (turn it on once the site is served only over https).
* **Front end:** no `innerHTML`, `dangerouslySetInnerHTML` or `eval` anywhere in `frontend/src` (searched); React escapes all rendered values. The token lives in `sessionStorage` (cleared when the tab closes). **The bundled nginx tier serves the static files with a strict CSP** (`frontend/deploy/security-headers.conf`; `default-src 'self'`, scripts from self only, no framing). It was verified in real Chrome against the production build (zero violations on 16 pages and the flow designer; an injected inline script is blocked: `frontend/e2e/csp_orchestrator.py`); the Vite dev server does not send it.
* **Every route requires authentication:** a test enumerates all 135 routes of the application and fails if one that is not on a short allowlist (login, health, SSO start/callback/metadata, docs; agents use their own signed protocol) answers anything but 401 without credentials.

## Uploads, secrets, egress (earlier slices)

Upload allowlist, content sniffing, generated object keys, hash-verified storage, malware-scan hook (fail-closed option), retention (#74-80); secrets encrypted at rest and never returned or logged; SSRF guard with DNS pinning for webhooks and connectors (#18-22); signed agent protocol with replay protection (#33-38).

## Dependency and static scanning (decision #92)

`python scripts/security_scan.py` runs `pip-audit` (installed Python packages), `npm audit` (frontend) and `bandit` (backend, medium+) and exits non-zero on any finding, so it can gate CI.
Result on 2026-12-19: **pip-audit: no known vulnerabilities; npm audit: 0 vulnerabilities; bandit (medium+): clean.** Bandit's 12 low findings were reviewed: `try/except/pass` on best-effort cleanup,
`random` used only for retry jitter, `xml.etree` imported only to *build* XML (all untrusted XML is parsed with defusedxml with DTDs forbidden or with lxml with entities disabled), and the SHA-1 in
WS-Security `PasswordDigest`, which the specification mandates (annotated `# nosec`). Advisory databases change daily: **re-run before every release**; this is a point-in-time result.
SQL injection review: the database connector uses SQLAlchemy Core with reflected tables (identifiers must exist in the database) and bound values; `test_connectors.py::test_db_read_schema_and_injection_safe` reads a hostile table name (`src; drop table src`); column and write paths were reviewed, not separately fuzzed.

## Not done / not verifiable here

* A real identity provider (OIDC or SAML), a real browser other than Chrome, real TLS termination, HSTS preloading.
* Penetration test by a third party; load/abuse testing of the login endpoint at scale (the rate limiter is in-process memory, so it is per API process: **behind several API processes use a shared limiter or the proxy's**).
* Multi-factor authentication (delegate to the identity provider by enforcing SSO), password breach-list lookups, session binding to device, WebAuthn.
* Secrets in an external vault (KMS/HashiCorp); the built-in store uses a configured Fernet key.


## Database connections (decisions #107-111)

Database connections follow the outbound policy like every other connector (they did not before this release), including every address behind an Oracle TNS alias; file
databases are confined to `UDI_DATABASE_FILE_DIRS`. Credentials are never accepted inside addresses (refused at save time) and are added to ODBC strings with escaping. Source
SQL is limited to one read-only SELECT by a literal-aware guard and runs in a read-only transaction where the database supports one: **defence in depth; the control is a
read-only database login for source connections.** Table and column names reach SQL only after being found in the database's catalogue, quoted; values are always bound.
The "test query" endpoint returns real rows and therefore needs `data.preview`; database error messages are stripped of the row values some databases echo. See DATABASE.md.

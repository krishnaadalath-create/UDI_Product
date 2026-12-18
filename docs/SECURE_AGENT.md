# Secure Agent

Runs inside a customer network, connects **outbound only** to UDI, and executes connector operations (database, REST, SOAP, SFTP, files, Fusion) against
systems the control plane cannot reach. See decisions #33-38.

## Trust model
| Party | Trusts | Enforced by |
|---|---|---|
| Control plane -> agent | Only instructions it signed | Agent verifies Ed25519 signature, addressee, expiry, replay |
| Agent -> control plane | Only requests signed by the enrolled key | Signature over method+path+body hash+timestamp+nonce; +-120 s skew; nonce table |
| Customer | Its own local policy | Policy checked before any secret read or connection |

A compromised control plane can ask the agent to do things only within the agent's local allowlist, and can never obtain credentials.

## Setup
1. Admin (`agent.manage`) -> **Agents -> Add agent** (or `POST /api/v1/agents/enrollments`) -> one-time token (shown once, expires, single use).
2. On a host in the customer network: `python -m udi.agent enroll --url <UDI URL> --token <token> --name <name>` writes `agent.json` and a private key (created exclusively, never overwritten).
3. Edit `agent.json` policy. It starts **empty = refuse everything**:
   - `allowed_types`: e.g. `["database","rest","sftp"]` (never `remote`)
   - `allowed_hosts`: host names, `.suffix`, `*.suffix`, `host:port`, CIDR (`10.4.0.0/16`). Every resolved address must be covered by some rule.
   - `allowed_dirs`: directories file-based connectors may touch
   - `require_https`, `allow_loopback` (default false)
4. Provide credentials locally: a secrets JSON file or `UDI_AGENT_SECRET_<NAME>` environment variables.
5. `python -m udi.agent run`. Server side needs `UDI_AGENT_SIGNING_KEY` (generate with `python -m udi.agent keygen-server`, which prints the variable assignment) on the API **and all workers**.
6. In **Connections**, choose the agent for the environment and give secret *references* (names), not values.

Existing databases: run Alembic (`0006`) and re-run bootstrap so Administrator gains `agent.manage`.

## Operations
- **Rotation**: `AgentRuntime.rotate_key()`; old key valid for `agent_key_grace_seconds`; `agent_key_max_age_days` configurable.
- **Revocation**: Agents page; immediate, queued RPCs fail.
- **Version gate**: `UDI_AGENT_MIN_VERSION`; outdated agents get no work.
- **Offline**: heartbeat stale -> `AGENT_OFFLINE` (retryable) and an `agent.offline` notification.
- **Logs**: local JSON lines; no secrets, no row data. Server-side activity records op, type, destination, outcome, timing, byte counts only.
- **Limits**: concurrency, per-op timeouts, 32 MB payload, read-session cap.

## Limitations (honest list)
- Data **transits the control plane** (encrypted by TLS, stored transiently in `agent_rpcs`); the agent is not a data-never-leaves product.
- Keys are Ed25519 request signing, **not X.509/mTLS**; TLS termination is up to the deployment.
- No agent auto-update; server signing-key rotation is not implemented.
- RPC queue is DB polling with payloads in DB: fine for moderate volume, not high throughput.
- Read sessions are lost if the agent restarts mid-read (the engine restarts from its checkpoint).
- Fusion spool/artifacts live on the agent's disk; nothing cleans them up.
- Tested against real local servers and a live API+agent on one machine; **not** tested across real networks/firewalls, Windows service install, or PostgreSQL.

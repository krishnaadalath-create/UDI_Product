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


---

# Whole execution on the agent ("data never leaves your network")

By default an agent only performs individual connector operations for UDI's workers, so the DATA transits UDI. In **whole-execution mode** the engine itself runs on
the agent: it reads the source, transforms, validates, routes and writes the targets inside your network. UDI never sees a row.

## What each side holds
| | UDI (control plane) | Agent (your network) |
|---|---|---|
| Flow definition (the immutable published version), connection settings, secret NAMES | yes (it sends them, signed) | yes |
| Credentials | never | local secret store only |
| Rows, record keys, rejected records and their messages | **never** | yes: local run database (`agent_runs.db`) |
| Checkpoints / idempotency state | status and counters | full state, so a run resumes after a crash |
| Generated files (Fusion FBDI/HDL, results) | no | agent's artifact directory |
| Progress | statuses, counters, error CODES with COUNTS per (target, node, code) | everything |

## Enabling it (BOTH sides must agree)
1. **Agent owner** (customer): in `agent.json` set `"allow_execution": true` (default **false**). Optional: `max_parallel_runs` (default 2), `run_db`, `artifact_dir`,
   `report_seconds` (default 2), `report_error_messages` (default **false**, see below). Restart the agent.
2. **UDI administrator** (`env.manage` in the environment): Agents page -> "Run executions entirely on an agent" -> choose the environment and the agent
   (or `PUT /api/v1/environments/{code}/agent-execution {"agent_id": ...}`). Refused unless the agent has reported that it allows it.
3. Every connection the flow uses in that environment must be configured with **secret references** (names the agent resolves locally) or need no credentials. A connection
   whose credentials are stored in UDI is refused with `AGENT_EXEC_SECRETS` before a run exists: UDI never ships a stored secret to anyone.

## What happens on a run
start/schedule/trigger/retry/resume -> run row (`agent_id` set) -> a UDI worker `hands off` a signed `run_flow` instruction -> the agent checks its LOCAL policy for **every**
connection (types, hosts, directories) before any secret is read or the run is accepted -> it runs the real engine with local checkpoints -> signed `run-report`s update the
run in UDI and return any pause/cancel request (applied at the next chunk boundary) -> final status triggers the normal notifications.

## Failure behaviour
* Agent offline / revoked / outdated / not consenting: fails fast at start with a clear code, or (if it goes away between start and hand-off) the job is retried after its lease, then fails.
* Local policy refusal: the run fails with `POLICY_DENIED ... refused by the agent's local policy`; nothing was read or written.
* Agent stops mid-run: no reports for `agent_run_stale_seconds` (default 180) -> UDI fails the run `AGENT_LOST` (swept by the scheduler and when the run is opened). **Retry** re-sends
  it and the agent resumes from its last committed checkpoint (no duplicates).
* A late report for a run UDI already settled is ignored.

## Record errors and messages
UDI shows "N record(s) rejected" per (target, node, code); the records stay on the agent: `python -m udi.agent runs` and `python -m udi.agent errors <run_id>` (local only).
Target error TEXT is withheld by default (only the exception class, e.g. `ConnectorError`), because driver errors can echo values from the data; set `report_error_messages: true`
to share the credential-redacted text (<=200 characters).

## Limits
* One agent per environment; no failover to another agent; an agent runs `max_parallel_runs` executions at once (an extra start is retried after the lease).
* Preview, schema discovery and connection tests with agent-bound connections still use per-operation agent calls, so SAMPLE rows from a preview DO transit UDI (explicit designer action).
* The agent's run database is a local SQLite file: back it up if resumability across disk loss matters; nothing cleans old runs up.
* Pause latency is up to `report_seconds` plus one chunk. Hand-off waits up to 30 s for the agent to accept.
* Verified against real agent processes on one machine (loopback), not across real firewalls or on a Windows service install.

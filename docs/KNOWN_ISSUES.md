# Known Issues / Limitations
- Executor is single-process and sequential across targets; no Redis workers, pause or cancel.
- Resume skips already-committed chunks by re-reading the stream (deterministic ordering assumed); source
  cursors are not yet used to avoid re-reading.
- Join/lookup right side is held in memory; no spill to disk.
- `validate_flow` does not yet check schema/field existence against discovered schemas.
- Source `where` and validate errors are keyed by `key` config on target, else first field value.
- CSV connector only: local directory, no encoding/delimiter detection beyond `delimiter` option.
- No secrets manager; connection configs are plain settings (no credentials exist yet).
- Python 3.15 / newest library versions were used locally; CI matrix not defined.

## Added with Phase 1/2 slice
- Login rate limiter and secrets provider are in-process (single instance only); use Redis/Vault adapters.
- JWTs cannot be revoked before expiry except by deactivating the user (checked every request).
- Only DEV/TEST/PROD ordering is enforced for promotion; custom environments are unordered.
- `.json` connector loads the whole file (50 MB cap); use `.jsonl` for large data.
- DB connector tested against SQLite only; same-file read+write is blocked by SQLite (source/target must differ).
- Source cursors are not yet used to skip re-reading on resume (records are re-read then skipped).
- One test-suite run took 390 s once (not reproducible; normal is ~10 s) - suspect local AV/OneDrive scanning.
- RequestValidationError responses still use FastAPI's default shape, not the `{"error":...}` envelope.

## Added with frontend slice
- Designer saves/validates the *draft* on the server; there is no client-side graph validation beyond cycle/port guards.
- Node ids can be renamed; a rename after publish creates a new draft (expected) but does not rewrite expressions
  that reference node ids (none do today).
- Dev tokens live in sessionStorage (XSS-exposed by nature); move to httpOnly cookie + CSRF before production.
- Only Chrome/Windows was used for browser verification; no cross-browser or mobile pass; layout below 900px is untested.
- Request-validation (FastAPI 422) errors are flattened client-side; server envelope still inconsistent for those.

## Added with queue + workers
- RedisQueue is verified only on fakeredis; real-Redis behaviour (WATCH under contention, persistence/failover) is untested.
- Pause/cancel latency = one chunk (chunk_size records); very large chunks delay control.
- On resume/redelivery the source is re-read and skipped up to the checkpoint (O(records) re-read; no cursor seek yet).
- Queue claim on SqlQueue under heavy contention relies on conditional UPDATE; PostgreSQL SKIP LOCKED not used.
- Progress shows records written, not a percentage (source totals are unknown for streaming sources).
- Graceful SIGTERM path is tested in-process; on Windows `taskkill /F` is a hard kill, so signal delivery to a real
  worker process was not exercised (hard-kill recovery was).
- A worker that loses its lease keeps running until its next chunk boundary (then stops); a duplicate chunk write is
  still prevented by idempotency keys.
- Secrets table is only as safe as UDI_SECRETS_KEY handling; no key rotation tool yet.

## Added with preview
- A preview time limit is only checked between read batches (<=200 rows): a connector blocking inside a single read call
  cannot be interrupted (the request thread stays busy until it returns).
- Aggregates/dedupe in a preview cover the sample only (flagged by a warning); joins are exact only if the reference side
  fits its cap (flagged when it does not).
- Existing databases must re-run `python -m udi.platform.bootstrap ...` to grant the new `data.preview` permission to the
  Designer role (seed is idempotent); until then designers get 403 on preview.
- Preview payloads can contain sensitive values and are shown unmasked to holders of `data.preview` (masking by field is not built).
- Preview rate limiter is in-process (per API instance).

## Added with scheduler
- Existing databases must re-run `python -m udi.platform.bootstrap ...` to grant `schedule.manage` to Operator/Administrator.
- Scheduler tick granularity is `UDI_SCHEDULER_TICK_SECONDS` (default 5 s): runs fire up to one tick late (within the misfire grace).
- Blackout windows skip (and record) rather than defer; a run skipped for overlap/blackout is not made up later.
- Interval schedules measure absolute elapsed time from creation/last edit (editing a schedule resets its anchor).
- Pinned-version dropdown in the UI offers v1-v5 only; use the API for other versions.
- Trigger calls take no parameters (always the pinned or latest deployed version, default flow settings).
- Retry timing is evaluated at scheduler ticks, so a retry may start up to one tick after its delay elapses.
- The HTTP-level rate limiters (login, preview, triggers) are per API process.

## Added with notifications
- Existing databases must re-run `python -m udi.platform.bootstrap ...` to grant `notification.manage` to Administrator.
- DNS rebinding: the SSRF check resolves the host just before sending but the HTTP client resolves again when connecting; a hostile
  DNS server could answer differently in that window. Mitigate with an egress proxy/firewall that blocks internal ranges.
- The 'dedupe' window for connection-test alerts is one minute; a persistently broken connection alerts again each minute it is tested.
- `execution.started` is sent once per run (not again on resume/retry).
- A run cancelled by a user sends no notification.
- Delivery history is not pruned automatically (retention policy not built).
- Webhook signing uses a shared secret per channel; no key rotation overlap period.
- Teams uses the Workflows (Power Automate) webhook format; the legacy Office 365 connector (MessageCard) format is not produced.

## Added with REST/SOAP/SFTP connectors
- Egress defaults deny private networks: customers with on-premises APIs/SFTP must set `UDI_ALLOW_PRIVATE_CONNECTORS=1` (and ideally
  `UDI_CONNECTOR_ALLOWED_HOSTS`) on API AND worker processes until the Secure Agent exists. Both processes must share the same policy.
- REST/SOAP writes are at-least-once with no read-back: without an idempotency header (or duplicate statuses) a partially applied chunk
  fails the target (`PARTIAL_WRITE`) and needs a human decision.
- A bare HTTP 500 from a SOAP service is never replayed (it may be a Fault); only 429/502/503/504 are.
- SOAP: no MTOM attachments, WS-Addressing, WS-Security signing/encryption; WSDL imports are not followed.
- SFTP durability is the server's: there is no fsync; a server crash can lose an acknowledged chunk (the ledger then says DONE for data
  that is gone). Prefer servers that honour `fsync@openssh.com`, or verify output after publish.
- SFTP reads re-stream and skip up to the resume point (no offset seek); very large files cost O(size) on resume.
- REST pagination `max_pages` guard (default 10,000) stops runaway APIs with an error rather than silently truncating.
- The notification webhook sender still uses its own SSRF check (DNS-rebinding window noted earlier); it has not been moved onto the
  pinned `SafeHttp` yet.
- Designer connector options are a JSON editor (with examples), not per-connector forms.

## Added with the Oracle Fusion pack
- **The Fusion action catalogue has not been verified against a live Oracle Fusion pod.** See docs/ORACLE_FUSION.md for the validation checklist.
- UDI_ARTIFACT_DIR must be a shared volume visible to API and ALL workers; otherwise a worker that did not spool a chunk cannot finish the run.
- No retention/cleanup of spool files, uploaded packages and logs (disk grows); no object-store adapter yet.
- Pause/cancel are not observed during the (bounded) polling phase.
- `connector.failure` notifications fire for any target whose error is a ConnectorError, including business import failures (IMPORT_FAILED) - slightly noisy.
- Existing databases need no migration for this feature (state lives in the artifact store).
- The in-memory run-info API for Fusion reads artifact files per request; very large artifact folders are listed on each call.

## Added with the Secure Agent
- Data moved through an agent transits the control plane and is held briefly in the `agent_rpcs` table (payload cap 32 MB).
- Request signing, not mTLS; no agent auto-update; no server signing-key rotation.
- Read sessions are lost on agent restart; Fusion spool on the agent disk is never cleaned.
- Existing databases must run migration 0006 and re-run bootstrap (new `agent.manage` permission).
- The Agents/Connections UI is covered by one real-Chrome run on a single machine (no cross-browser, no real network separation).

## Added with approval workflows
- Only deployment is gated. A user with `flow.publish` can still publish freely, and connection changes are not approval-controlled.
- Existing databases: run Alembic 0007 and re-run bootstrap (new `approval.decide` permission and `Approver` role; grant it to the right people).
- Policies are per environment and apply to everyone, including administrators; there is no break-glass path. Removing a policy (an audited, `env.manage`
  action) is the only way around it.
- Notifications go to channels, not to individual approvers; people must open the Approvals page (the tab shows a pending count) or watch a channel.
- The diff compares step ids and configuration for equality; it is a review aid, not a semantic comparison.
- Expiry is lazy (on access); an expired row may show as PENDING/APPROVED in the database until something touches it.

## Added with user/role administration
- Passwords are set by an administrator and handed over out of band (no email invitations or self-service "forgot password"). No MFA/SSO.
- No password expiry or account lockout; only the existing per-minute login rate limit.
- Roles cannot be customised; the five built-in roles are shared by all organisations.
- Session invalidation uses whole-second token times: a token issued in the same second as a password change is not revoked.
- Users cannot be deleted, only disabled (audit history references them).
- Existing databases need Alembic 0008.

## Added with mapping templates
- Only Map-step mappings are templated; join/lookup/validate configurations are not.
- Template usage is computed from each flow's latest version only; older published versions that reference a template are not listed.
- There is no automatic propagation: updating a step to a newer template version is a manual, per-step action (by design, #47).
- The editor does not know source/target schemas, so field names are typed (the sample run is the check); no auto-mapping suggestions yet.
- Existing databases need Alembic 0009. Import accepts only the `udi-mapping-template/1` format.


## Added with the dashboard
- Aggregates are computed on request from the run table (newest 5,000 runs in the window); there is no metrics store, time-series database or tracing. Very busy installations should use a short period (the page warns when truncated).
- No alerting from the dashboard itself; "Needs attention" is a view, notifications are the delivery path.
- Schedule health is limited to counts of MISSED / FAILED outcomes in the window and "overdue" (next run later than its misfire grace); it cannot tell why a scheduler stopped.
- Connection health is not on the dashboard (there is no stored connection-health history, only on-demand tests).
- Day buckets are UTC days; labels are shown in the browser's local time. Percentiles are nearest-rank over successful runs only.
- Landing page changed from Integrations to Dashboard; the E2E scripts that assumed the old landing page (designer-flow, users, async, preview) were updated and all have been re-run and pass.


## Added with licensing
- Worker capacity limits concurrent executions per organisation, NOT the number of worker processes (workers are shared); resume of a paused run and the worker's claim of an already-queued run are not re-checked.
- Offline model: no revocation before `not_after`, no clock-rollback detection; anyone controlling the server, its clock or the trusted keys can bypass it. A commercial control, not DRM.
- Domain rule applies when CREATING users; existing/out-of-domain users keep working (listed on the Licence page). The CLI-bootstrapped admin is not checked.
- Downgrades never delete data: over-limit environments/connections stay, only new creation and unlicensed-connector runs are blocked.
- The vendor key pair in the tests/E2E is generated per run; the real vendor key must be generated by EdvenswaTech (`python -m udi.licensing keygen`) and its public half configured. None is shipped.
- Enforcement is ON by default in `udi.api.main` / `udi.scheduler`: existing deployments must install a licence (or set `UDI_LICENCE_ENFORCEMENT=off` in dev). Existing databases need Alembic 0010 and a re-run of `udi.platform.bootstrap` for the new permission. All older E2E orchestrators set enforcement off (all were re-run and pass, see TEST_RESULTS).
- Licence expiry/grace are evaluated against the server clock; the UI banner refreshes every 60 s.


## Added with approvals for publishing
- Publishing has ONE policy for the whole organisation (not per integration or per environment); per-integration or per-folder policies are not implemented.
- Only global approvers (approval.decide in every environment) can decide publish requests; there is no way to name a smaller approver group.
- The draft-edit cancellation compares definitions only: changing a flow's name/description (not part of the definition) does not void an approval.
- Removing the publish policy while a request is open leaves that request to expire; if a policy is re-enabled within its validity the still-valid approval for the same unchanged draft can be used.
- The deploy-approval E2E was re-run and passed; the Approvals page changed (Action column, extra policy row), so scripts written against the old "Environment" column header would need updating.
- Existing databases need Alembic 0011. The publish approval E2E edits the draft through the API (the endpoint the designer's Save uses), not by dragging nodes in the canvas.


## Added with mapping suggestions
- Name matching is rule-based with a small English abbreviation/synonym list (`ABBREVIATIONS`, `_SYN_GROUPS`); other languages, domain jargon and unusual abbreviations are not recognised. It never uses sample data, so two differently named fields holding the same thing are not matched.
- Types come from schema discovery; for CSV/JSON/REST sources they are inferred from the first ~200 rows, so a column that looks numeric may not be.
- Supported only where the field list is known: one source (through filter/dedupe/validate) or an earlier Map step without "keep unmapped", and one target that already exists in the environment (a target that does not exist yet has no schema to match).
- Suggestions produce plain `source` or `expr` mappings; they do not suggest constants, joins, lookups, concatenations (e.g. first+last -> full name) or splits.
- `to_date` conversion assumes YYYY-MM-DD; the warning says so, the engine rejects rows in other formats.
- The CSV target writes into the existing file's header layout, so target columns with no mapping stay blank (observed in the E2E: unticked `Department` was empty in the output).


## Added with environment promotion
- Promotion is linear per organisation (one path); branching pipelines (e.g. DEV -> TEST -> UAT and DEV -> TEST -> PROD) and per-integration paths are not supported.
- Manual runs (`POST /executions`) always name a version; only schedules and API triggers without a pinned version follow the ACTIVE version.
- A rollback target must itself have passed through the path before (it must have been deployed to the previous stage), otherwise it is blocked by the order rule. Retiring versions is not exposed in the API, so a retired version's deployments still count as history only.
- Two simultaneous promotions of the same version into the same environment, WITHOUT an approval policy, can both succeed (two identical history rows); with an approval policy exactly one wins (compare-and-swap). The result is the same active version either way.
- "Same endpoint settings as the previous stage" compares non-secret settings and agent binding only; it cannot see that two different secret references point at the same system, or that a differently written URL is the same host.
- Promotion carries the flow definition only: connections, schedules and triggers are per-environment objects and are never copied by it (by design, #65). Missing ones are reported as blockers/warnings.
- Existing databases need Alembic 0012; old deployment rows read as `via=deploy`.
- The agents E2E script was timing-sensitive (see TEST_RESULTS) and is fixed; the UI itself ignores a click on "Test connection" made in the instant the form is still finishing a Save. Harmless for a person, but worth knowing when writing browser tests.

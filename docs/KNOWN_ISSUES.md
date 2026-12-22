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


## Added with the object-store adapter
- Verified only against `moto` (an independent S3 implementation over HTTP) and the product's own scenarios; never against AWS S3, MinIO, OCI or another real service. Behaviour of real services (consistency, multipart limits, SSE-KMS permissions, throttling) is untested.
- Artifacts are whole-in-memory bytes with a single PUT: no streaming or multipart upload for very large files.
- `exists()` cannot distinguish a missing bucket from a missing object (S3 HEAD limitation); use the storage check after configuring.
- No automatic retention/cleanup of finished runs' artifacts in either backend; use bucket lifecycle rules or filesystem jobs.
- Credentials for the store come from the environment/credential chain, not from the UDI secrets store; rotating them means restarting API and workers (a role/IRSA avoids that).
- The local backend still needs a shared volume for multi-node deployments.
- The storage probe object is deleted after the check, but a crash between write and delete would leave one `_udi_probe/*` object.


## Added with whole execution on the agent
- Verified on one machine with real agent PROCESSES over loopback, not across real networks/firewalls, as a Windows service, or on PostgreSQL.
- One agent per environment, no failover; an agent at capacity makes extra starts wait for the next lease (up to the worker delivery cap), then fail.
- Preview and schema discovery with agent-bound connections still go through per-operation agent calls, so SAMPLE rows from a preview transit UDI.
- The agent's run database is a local SQLite file with no automatic cleanup; losing it loses resumability and the rejected-record details.
- Target error text is withheld by default (exception class only); with `report_error_messages` it is credential-redacted and truncated but may still contain data fragments if a driver echoes them: that is the owner's explicit choice.
- Agent runs count toward licence worker capacity (QUEUED/RUNNING), but the licence cannot limit how many agent processes exist.
- Pause/cancel take effect at the next chunk boundary plus up to `report_seconds`; a paused run that is then cancelled in UDI is settled in UDI only (the agent's local copy stays paused).
- Existing databases need Alembic 0013; existing agents must be upgraded to this version before they can run executions (older agents ignore the new heartbeat fields and have no `run_flow`).
- Fusion artifacts produced on the agent live in its artifact directory; the artifact download API cannot fetch them (they are not in UDI).


## Added with file management
- Verified against a fake `clamd` (real INSTREAM protocol) only, never a real ClamAV; with the scanner optional and `UDI_SCAN_REQUIRED` off, files are accepted unscanned (visibly).
- Detection/validation and the row-count pass run synchronously in the upload request; very large files are slower to accept (no background processing status).
- Upload size limits are enforced by UDI (Content-Length gate + hard cap while streaming); a reverse proxy in front should enforce its own limit too.
- Excel: .xlsx only; cached formula values; merged cells/multi-row headers not interpreted. JSON arrays over 64 MB are refused (use JSON Lines). Non-ISO dates stay text.
- No legal hold, folders, tags, cross-environment sharing or SFTP ingestion into managed storage (SFTP is read directly by flows).
- Uploaded files are not usable by executions on a Secure Agent (they live in UDI).
- Existing databases need Alembic 0014 and a re-run of `udi.platform.bootstrap` for the new permissions.
- A spreadsheet application opening a downloaded CSV may evaluate cells beginning with = + - @ (CSV injection); UDI does not modify uploaded content.
- Windows: openpyxl needs a file OBJECT for temporary files without an extension (handled); the symlink escape test of the local artifact store is still skipped without privilege.


## Added with the XML connector
- Reading is by repeating record element with a flat view (dotted columns, `[n]` for repeats); mixed content (text interleaved with child elements), comments and processing instructions are not represented, and an element's text next to children is dropped.
- XML Schema (XSD) validation, XPath selection and XSLT are not supported; namespaces are ignored in names (two elements differing only by namespace collide).
- Detection needs a first pass over the document and the read a second (streaming both); a multi-GB file is read twice.
- Writing: one output document per target; an existing file is only appended to by re-reading it (streamed), the root element name of the existing file is replaced by the configured one. Characters invalid in XML 1.0 are replaced with U+FFFD. Sidecar files `<name>.udi-final` (last published run) and `<name>.udi-parts/` (scratch) sit next to the output.
- SFTP XML reads download the whole file first (size-capped by `max_bytes`) like json/xlsx; there is no XML write over SFTP.


## Added with security hardening
- **Everyone must sign in again once after upgrading:** tokens without a session id are refused. Agents are unaffected (their own protocol).
- **Single sign-on was tested only against identity providers written for the tests** (OIDC mock; SAML responses built with signxml). No real provider (Okta, Entra ID, Keycloak, ADFS, Google) was available; SAML was not exercised in a browser. Not supported: signed SAML requests, single logout, encrypted assertions, IdP-initiated SAML, OIDC back-channel logout, refresh-token use, claims other than `sub`/`email`/`name`/one group claim.
- Signing out in UDI does not sign the person out of the identity provider.
- The login rate limiter and the lockout *counter timing* are per API process for the in-memory part (the lockout itself is in the database and shared); behind several API processes use the proxy's rate limiting too.
- The Origin check requires the proxy to pass the browser's `Host` (or `UDI_TRUST_PROXY=1` with `X-Forwarded-Host`); a proxy that rewrites Host makes every state-changing browser call fail with `CSRF_ORIGIN` (this is what the first Chrome run showed with the Vite proxy; fixed there with `changeOrigin: false`).
- A form field over 1 MB (an oversized SAML response) is refused by the web framework with a plain 400 rather than UDI's error format.
- The static front end has no Content-Security-Policy of its own: set one at the web server (example in docs/SECURITY.md). The API sends its own.
- Dependency scan results are a point-in-time snapshot (2026-12-19); re-run `scripts/security_scan.py` before each release.
- The E2E bootstrap passwords changed (`mp-zebra-orbit-pass-1`, `e2e-zebra-orbit-pass-1`) because the new policy refuses `admin` inside the administrator's password; older recorded transcripts in TEST_RESULTS.md mention the old values.


## Added with the Oracle EBS connector
- **Tested against a simulator only.** The ISG URL shape, the `<operation>_Input`/`RESTHeader`/`InputParameters`/`OutputParameters` envelope and the status field names follow documentation as understood by the authors; the concurrent-request actions assume a customer-built ISG wrapper (Oracle exposes none by default). Expect catalogue overrides on first contact with a real instance.
- ISG token authentication is not implemented (basic, bearer, OAuth2 client credentials and API key are, via the shared HTTP stack).
- No direct database access to EBS from this connector; no concurrent-request log/output retrieval (view them in EBS); no EBS Business Events.
- A flow cannot order two targets, so "load interface table, then run the import program" is two flows chained by a schedule/trigger.
- A single request is submitted per target per run; programs needing a request set, repeat schedules or print/notify options are not modelled (add them in the ISG wrapper).
- Records read through `flatten` keep a repeated structure inside a record as a JSON string.
- The paged read relies on the operation's own deterministic ordering for resume (like the database connector).


## Added with performance and load testing
- All numbers are from one machine with SQLite on local disk and loopback (see docs/PERFORMANCE.md); nothing was measured on PostgreSQL, Redis, S3, a real network, several machines, or for hours (no soak/leak test).
- One Python process does not scale across concurrent clients; run several (`uvicorn --workers N` or several containers). The login rate limiter's counters and the new dashboard cache are per process.
- The dashboard statistics can be up to `UDI_DASHBOARD_CACHE_SECONDS` (5) old; set 0 for exact numbers (costs ~55 ms CPU per call with 5,000 runs in the window). It still aggregates up to 5,000 runs in Python rather than in SQL.
- File targets: use chunk sizes in the thousands. The CSV connector fsyncs per chunk (~40 ms on the test disk), so 500-row chunks run 3-5x slower than 5,000-row chunks.
- The SQL queue claims ~130-210 jobs/s on SQLite (single writer); fine for executions, not a general message bus.
- `GET /flows` is not paginated (one query, but the whole list); at tens of thousands of flows it needs paging.
- One unexplained observation: `/healthz` at 64 simultaneous clients against 4 processes timed out 16 requests once in three runs (not reproduced).
- Executions running during API load, and large canvases/tables in the browser, were not measured.


## Added with the deployment files
- **Never built or run with Docker, applied to Kubernetes, executed by a CI runner, or run on PostgreSQL or Redis.** The CI jobs `postgres`, `compose-smoke` and `kubernetes-manifests` are the first real tests; expect small fixes. See "What was and was not verified" in docs/DEPLOYMENT.md.
- The nginx configuration has never been loaded by nginx (its static-app behaviour and CSP were verified through a Python re-implementation with the same headers).
- Rolling upgrades are not guaranteed zero-downtime (migrations are not written to be compatible with the previous version); Redis loss recovery, PgBouncer and multi-node behaviour were not tested.
- No metrics endpoint (Prometheus) and no distributed tracing; operations rely on logs, `/healthz`, `/readyz` and the Dashboard.
- Connection counts grow with `pods x processes x 3 pools`; the example settings can exceed PostgreSQL's default `max_connections` (see the connection arithmetic in DEPLOYMENT.md).
- `requirements.lock` was generated on Windows; pip adds platform-specific extras elsewhere. Python 3.15 and Node 26 are the tested runtimes; other versions are unverified.
- Egress NetworkPolicies, secrets-manager integration, image signing/scanning and SBOMs are not included.
- The compose file trusts `X-Forwarded-For` from any peer (`FORWARDED_ALLOW_IPS=*`), which is only acceptable because the API port is not published.


## Added with database sources, targets and lookups
- **Only SQLite and Microsoft Access (through ODBC) were available as real databases.** PostgreSQL, Oracle, SQL Server, MySQL/MariaDB and other ODBC databases were exercised only up to a real driver connection attempt (closed port); their SQL generation (quoting, IN lists, read-only transactions, savepoints, type mapping, Oracle upper-case names) has not been executed against a server.
- **Behaviour change:** database connections now obey the outbound policy (private hosts need `UDI_ALLOW_PRIVATE_CONNECTORS=1` or a Secure Agent) and SQLite/Access files need `UDI_DATABASE_FILE_DIRS`.
- **Behaviour change:** a database target now rejects bad rows individually and writes the rest; the previous all-or-nothing behaviour is `on_row_error=fail_chunk`.
- No incremental (watermark) extraction, no native bulk loaders, no stored procedures as sources or targets, no DDL (UDI never creates or alters business tables; it does create its own `udi_write_ledger`).
- Upsert is correct for one writer per table; concurrent writers of the same keys can have rows rejected by the unique key.
- Generic ODBC relies on statement-level atomicity to isolate refused rows (use `fail_chunk` for PostgreSQL over ODBC); some drivers report column metadata wrongly (Access: nullability).
- A crash between a chunk's committed write and its checkpoint loses that chunk's per-row reject records (the rows themselves are correct).
- The read-only SQL guard is keyword-based: it can refuse a harmless query that uses a reserved word as an unquoted name (quote it), and it cannot see side effects of functions called by a SELECT.
- References through a Secure Agent are loaded once (200,000-row limit) when the flow runs on the control plane.
- The mapping sheet's lookups still use a separate source step (reference read fully).
- `backend/requirements.txt` in this working copy contains five pasted PowerShell lines (environment variables, including an administrator password); pip and the Docker build cannot read the file until they are removed (`test_every_line_of_requirements_txt_is_a_requirement` fails until then).

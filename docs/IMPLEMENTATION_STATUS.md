# Implementation Status (as of 2026-12-22, after database sources, targets and lookups)

## Done and tested (49 passing tests: `cd backend && python -m pytest`)
**Engine (slice 1):** Connector SDK, safe expressions, graph validation, operators (map/filter/join/lookup/
union/aggregate/dedupe/validate/route), executor with per-target pipelines, chunk checkpoints, resume,
selective target retry, reconcile-before-write, error records.

**Platform (slice 2):**
- Schema + Alembic migration `0001` (organizations, environments, users, roles, permissions, role_permissions,
  user_role_assignments, connections, connection_environment_configs, flows, flow_versions, flow_deployments,
  audit_events + execution_runs/target_runs/checkpoints/error_records). Verified: upgrade, downgrade, re-upgrade,
  and `alembic check` (no model drift) on SQLite.
- Auth: scrypt passwords, JWT (HS256, min 32-char secret enforced), per-request active-user check (deactivation
  is immediate), login rate limit, failed logins audited.
- RBAC enforced server-side on every route; roles Administrator/Designer/Operator/Viewer; env-scoped assignments
  (NULL env = all). Tested: viewer/designer denied, DEV-only operator denied TEST, cross-env execution/error/retry
  access denied, cross-organization isolation (404, no leakage).
- Connections: logical connection + per-environment config; secrets go to a `SecretsProvider`, never to DB/API/
  audit (tested); secret-looking keys rejected in `settings`; connection test, schema discovery, health status.
- Flows: draft -> validate -> publish (sha256 checksum, validation gate) -> immutable (API + ORM guard); editing
  a published flow creates a new draft version. Deployments with DEV->TEST->PROD promotion order; execution
  requires the exact version be deployed to the environment.
- Executions via API run the published version, resolve connections per environment, retry/resume endpoint,
  payload masking unless `execution.view_payload`.
- Append-only audit log (ORM guard) with privileged-operation events.
- Connectors: CSV, JSON/JSONL, Excel (read), SQL database (reflection-safe identifiers, atomic idempotency ledger).

## Mapping templates (decisions #47-49)
- Done and tested: versioned immutable templates, validation, sample run, apply/update/save-as/detach in the Designer, drift recording at publish, usage and
  "behind" reporting, JSON export/import, archive, audit; Mapping templates page; migration 0009; 8 API tests (including a real flow run) + real-Chrome E2E
  (`frontend/e2e/mapping_templates*.{mjs,py}`).
- Not done: schema-aware mapping (auto-suggest from discovered source/target fields), type conversion rules beyond expressions, lookup/join templates (only Map steps),
  template-level approvals, spreadsheet (CSV/Excel) import of mapping documents, bulk "update all integrations to latest", template sharing across organisations.

## User and role administration (decisions #44-46)
- Done and tested: user list with scoped roles, create, rename, disable/enable, grant/revoke roles (all environments or one), admin password reset, self-service
  password change, read-only role/permission matrix, last-admin guard, session invalidation on password change, audit; Users and Account pages; migration 0008;
  7 API tests + real-Chrome E2E (`frontend/e2e/users*.{mjs,py}`).
- Not done: SSO/OIDC/SAML, MFA, password reset by email / invitations, password expiry and lockout policy, custom roles, user deletion (disable only), groups,
  "last sign-in" display, bulk import.

## Approval workflows (decisions #39-43)
- Done and tested: per-environment deployment approval policies, request/approve/reject/cancel/expire, N distinct approvers, no self-approval, single-use
  checksum-bound approvals, `Approver` role + `approval.decide`, audit, notifications, Approvals page (queue, detail with diff, policies), request form in the
  Designer, migration 0007, 14 API tests + a real-Chrome E2E (`frontend/e2e/approvals*.{mjs,py}`).
- Not done: approvals for publishing flows, for connection/config changes, for executions, or for schedules; delegation/out-of-office; approver groups
  (approvers are anyone with the permission); emailing individual approvers (only channel notifications); auto-deploy on final approval (deliberately manual).

## Secure Agent (docs/SECURE_AGENT.md, decisions #33-38)
- Done and tested: signed protocol, local policy, enrollment/rotation/revocation, RemoteConnector + gateway, agent runtime/CLI, API, `agent.offline`,
  frontend Agents page and per-environment agent binding with secret references (41 agent tests incl. a live API + the real agent runtime).
- Real-Chrome E2E done (`frontend/e2e/agents.mjs` + `agents_orchestrator.py`). Not done: see Limitations in SECURE_AGENT.md.

## Oracle Fusion connector pack (docs/ORACLE_FUSION.md, decisions #28-32) - **UNVERIFIED against a real pod**
Connector type `fusion`: REST resources (paging with hasMore, filters, create/upsert), BI Publisher reports (SOAP), **FBDI** (generate zip ->
validate -> UCM upload + import job -> ESS polling -> job/import ids + errors), **HDL** (`.dat` zip -> UCM -> data-set load -> poll -> messages),
**ESS** job target. Versioned, overridable action catalogue; immutable versioned FBDI/HDL templates; durable chunk spool in a new artifact store;
phase-persisted submission (resume polls, never resubmits; ambiguous submits fail as UNCERTAIN_SUBMISSION); warning policy; results as artifacts with
permission-gated detail and audited downloads. UI: Fusion templates page, Fusion job panel on the execution page (ids, status, counts, messages,
artifacts), designer examples, connection hints. Engine: executor now passes target node `options` to the connector (a latent bug: they were
ignored before), run/target ids and chunk size; preview shows an FBDI target's template columns. Tests: artifacts 13, files 24, Fusion 38 (against the simulator), API 8;
real Chrome E2E with API + worker + simulator. Bugs found/fixed: target options never reached connectors; BIP response path; artifact store raised raw
OS errors on directory reads (500s); panel went stale at completion.

## REST / SOAP / SFTP connectors (docs/CONNECTOR_SDK.md, decisions #23-27)
**REST:** auth (none/basic/bearer/api-key/OAuth2 client-credentials with caching + one refresh on 401); pagination (offset, page,
cursor, next-URL, Link header) with a same-origin guard on API-provided links; `Retry-After`-aware retries, rate limiting, bounded
responses; writes per record or batch, PUT/PATCH path templates (URL-encoded), idempotency header, duplicate statuses, external ids.
**SOAP:** 1.1/1.2, namespaces, WS-Security UsernameToken (text/digest), hardened XML (XXE/entity bombs refused), WSDL operation
listing, offset/page/token pagination, faults reported as faults (never replayed). **SFTP:** pinned host key (mandatory), password or
private key (+passphrase), csv/tsv/jsonl/json/xlsx + globs, streaming, ledgered idempotent writes with crash rollback, atomic
`.part`->rename publish via the new `finalize_write` hook, path confinement incl. server realpath. **Shared:** egress policy (SSRF)
with IP pinning + SNI; safe HTTP layer. Designer: connector-options editor with one-click examples + inline JSON validation;
Connections page suggests setting/secret names per connector type. Tests: 6 egress + 34 REST + 15 SOAP + 19 SFTP + 6 platform (API) -
all against real local HTTP/HTTPS(TLS with a throwaway CA)/SFTP servers; verified in real Chrome with live REST + SFTP servers.
Bugs found + fixed: limiter slept on first request; HTTP 500 not retried for replay-safe writes; SOAP Faults arrive as HTTP 500
(must not be retried); pinning only the first resolved address broke dual-stack hosts (now tries validated addresses in order);
SOAP auto record detection; SFTP crash recovery must not guess the file (ledger names it); looks-secret check rejected legitimate
settings (`token_url`, `api_key_name`, ...).

## Notifications (docs/ARCHITECTURE_DECISIONS.md #18-22)
Channels: **email (SMTP: STARTTLS/SSL/none, auth)**, **Microsoft Teams (Adaptive Card via Workflows webhook)**, **signed webhook**.
Events: execution started / completed / failed / partial, connector failure (target died on a connector error, or a connection test
failed), worker failure (worker stopped reporting while holding a run), schedule failure (missed / error / not deployed; overlap and
blackout skips are normal and not alerted). Per channel: event selection, environment + integration scope, repeat-alert limit,
enable/disable, **send test** (synchronous, reports the real error), delivery history with retry of abandoned items. Outbox +
dispatcher process (`python -m udi.notifier`), idempotent, throttled, backoff, SSRF-guarded, redacted, secrets write-only,
new permission `notification.manage` (Administrator; org-level). Migration 0005.
Tested: 25 unit tests (SSRF matrix incl. IP-encoding tricks, redaction, HTML/subject injection, Adaptive Card shape) + 31 end-to-end tests
against REAL local HTTP and SMTP servers (retry/backoff timing, permanent vs transient, redirects not followed, abandon after 6,
manual retry, 5 concurrent dispatchers deliver once, expired-lease recovery, throttling, filters, worker-crash alert, schedule alerts,
connection-test alert, partial-update of secrets, permissions + org isolation). Verified in real Chrome with real API + worker +
notifier processes.

## Scheduler & triggers (docs/ARCHITECTURE_DECISIONS.md #13-17)
`python -m udi.scheduler` (safe to run several). Schedule kinds: **cron** (5-field), **interval** (>= 60 s, drift-free from an
anchor), **calendar** (monthly: day N / last / last business day; or explicit dates). IANA time zones with explicit DST rules.
Per schedule: pinned version or latest deployed, **blackout windows** (weekdays / overnight time windows / date ranges),
**overlap prevention** (skips are recorded), **misfire grace**, **retry policy** (N retries, delay, only unfinished targets
from checkpoints), enable/disable (no backlog replay), run-now, next-5-times preview (server computed, shows blackout hits),
full **history** (TRIGGERED / SKIPPED_OVERLAP / SKIPPED_BLACKOUT / SKIPPED_NOT_DEPLOYED / MISSED / ERROR + final status +
retries used). **API triggers**: bearer-token webhook (`POST /hooks/{id}`), token hashed + shown once + rotatable. New
permission `schedule.manage` (env-scoped; Administrator + Operator). Migration 0004. UI: Schedules page (builder with live
preview, blackout/retry editors, history, run-now, pause/resume, delete) and API triggers section.
Tested: 9 timing tests (incl. DST spring-forward/fall-back), 13 scheduler tests (controllable clock: overlap, blackout,
misfire, no burst, 6 concurrent schedulers -> exactly one fire, crash recovery, retry policy/exhaustion, pinned version,
one-off dates), 12 API tests (validation, permissions, env/org isolation, trigger token security). Verified in real Chrome with
separate API + worker + scheduler processes: a 1-minute schedule fired on its own and executed on the worker.
Bugs found/fixed: croniter double-fires daily fixed-hour jobs on DST fall-back (guard added); and several test-design traps.

## Preview (docs/ARCHITECTURE_DECISIONS.md #10-12)
`POST /flows/preview` runs the real pipeline on a sample of real data for ANY node (source, intermediate, target = exactly
what the sink would receive incl. its `columns`), on the designer's current unsaved canvas. Returns columns, rows, rows in
sample, rejected count, per-record errors with payloads, per-source sampling stats and warnings; never writes. Join/lookup
reference sides are read far past the main-side sample. Designer UI: Preview tab (node picker, row limit, sample size),
"Preview this node" in Properties, "Preview every target" (tabbed results), stale marker when the canvas changes,
problems + node highlighting on invalid graphs, error rows link back to the offending node. New `data.preview` permission
(environment-scoped, audited, rate-limited). Bugs found + fixed via real-flow testing: error record keys were `None` when
the key field did not exist yet (also affected real runs); target preview leaked non-target columns; connectors raised raw
FileNotFoundError (now typed NOT_FOUND); uppercase column headers; and an **authorization-model gap** (env-scoped designers
could not list/design flows) fixed with an any-scope rule for org-level objects. Verified in real Chrome.

## Async execution (queue + workers) - see docs/EXECUTION_ENGINE.md
`POST /executions` -> 202 QUEUED; separate worker processes execute. Pause / resume / cancel / retry (all async),
overlap prevention, lease+heartbeat queue (Memory/Redis/SQL backends), graceful shutdown, crash recovery, poison
protection, worker registry + `GET /system/workers`, shared **encrypted** secrets store (Fernet, key from env) so
workers can read what the API wrote, migration 0003. UI: live-polling execution page with Pause/Resume/Cancel/
Retry and a Workers & queue page. Verified with real separate processes (API + 2 workers): hard-kill of a worker at
48k/400k rows -> takeover -> exactly 400,000 sequential unique rows; pause held with zero writes; second run overwrote
the first; cancel. Browser E2E of the async UI also passed. Bugs found+fixed this slice: Redis FIFO tie-ordering,
stopping worker re-claiming its own job, retry body required, overwrite-mode silently appending on repeat runs
(data-duplication bug in the CSV sink), stale paused/finished fields.

## Frontend (frontend/, React 19 + TypeScript + Vite + @xyflow/react)
Pages, all wired to real APIs (no mock data): Login; Integrations list/create; **Mapping Designer**; Connections
(create, per-environment settings, write-only secrets, test); Executions list + detail; Audit.
Designer: drag-or-click palette, 11 node types with colour-coded categories, typed port handles (join left/right,
lookup main/ref, one output port per route + default), cycle/duplicate-input guard, structured property forms
for every node type, schema discovery panel, save draft / server validation (errors highlight nodes) / publish /
deploy / run, unsaved-changes guard, read-only mode without `flow.design`. Execution detail: per-target status,
selective "Retry this target", record errors with masking. UI hides controls using `/me` permissions (hint only;
the backend enforces).
Verified: typecheck clean, production build OK, 8 unit tests (graph conversion/ports/cycles/row adapters), and a
real-Chrome (Playwright) run of: bad-password error, login, create+configure+test connection, server rejection
of secret-looking settings, build a many-to-one left-join flow by dragging nodes, schema discovery, validate,
invalid-edit blocks publish, publish, deploy DEV, run -> correct joined.csv on disk. The run exposed and I fixed
4 UI bugs (reload blanking forms, remount losing status, fitView zoom, squeezed canvas controls).
Backend additions this slice: `GET /executions`, permissions in `/me`, `execution_runs.org_id` (migration 0002)
and a **cross-org execution access fix** (runs were scoped by environment code only) with regression test.

## NOT done (do not treat as complete)
Preview gaps: not yet for REST/SOAP/DB-query sources beyond table reads; no 'preview with a specific key' / row search; no
save-preview-as-test-case; no column-level lineage view; previews of very wide tables are unvirtualised (200-row cap).
Fusion gaps: no live-pod verification; chained/child ESS jobs not followed; no OAuth JWT-assertion/mTLS; HDL best-effort; no artifact retention/cleanup or
object-store adapter; pause/cancel not observed during polling; no Secure Agent. Connector gaps: no OAuth2 authorization-code / mTLS / AWS-SigV4; no REST upsert/PATCH-by-diff; no SOAP MTOM/WS-Addressing/signing; SFTP: no
resume-by-offset for huge files (re-read then skip), no post-read archive/delete, no xlsx write; no Secure Agent yet (private networks need
UDI_ALLOW_PRIVATE_CONNECTORS=1). Notification gaps: no per-user subscriptions/in-app inbox; no digest/batching; no SMS/Slack (use webhook); no escalation; email has no
attachments/templates customisation; DNS-rebinding window (see decision 20). Scheduler gaps: no event-driven triggers (file arrival, webhooks in); no calendar of
business holidays; no 'defer until blackout ends' option (blackouts skip); no per-schedule concurrency other than one-active-run;
schedules reference flows by code (deleting a flow is not yet blocked while schedules exist).
Frontend gaps: Dashboard, user/role administration UI, Connector Registry, Mapping Templates, Schedules,
Monitoring, Licensing pages; field-level (schema-aware) mapping UI with drag between
fields; per-target execution progress/polling; automated browser tests in CI (script is manual); accessibility
audit (labels/focus styles exist; canvas keyboard operation not verified); SSO login.
React frontend/designer (none), PostgreSQL verification (no Postgres/Docker available here; schema is portable
and migration tested on SQLite only), OIDC/SAML SSO, user-facing session revocation list, object-storage
file upload API, REST/SOAP/SFTP/XML connectors, corrected-record reprocessing, scheduler, notifications, monitoring/dashboard APIs, licensing,
templates, approval workflow (publish is a single permission), Secure Agent, Oracle Fusion pack, Python
sandbox, previews, Docker/CI, TLS/CSRF/SSRF hardening, and most of the 13 requested design docs.

## Still NOT done in this area
Verification against a REAL Redis server and PostgreSQL (none available here; Redis tested on fakeredis only);
Docker files are untested; scheduler/triggers; notifications; metrics/tracing; worker autoscaling; per-flow
concurrency policies beyond one-active-run; DB sinks have no overwrite mode (append only).

## Recommended next
(1) Frontend foundation + designer against these APIs; (2) Redis/worker execution so API calls return
immediately and pause/cancel become possible; (3) preview endpoints; (4) verify on real PostgreSQL in CI.


## Added: dashboard (after mapping templates)
`GET /api/v1/dashboard` + `/dashboard` page (now the landing page): run counts by status, success rate, records
written/rejected, average and p95 duration, runs-over-time chart (hour or day buckets), integrations failing most,
recent failures (with the run's or its target's error, 200 chars), active runs, next schedules, approvals
(awaiting you), and for admins workers/queue, Secure Agents and notification delivery. A "Needs attention" list is
derived from the same numbers (failures, no live worker with jobs waiting, offline agents, overdue/missed schedules,
approvals awaiting you, undelivered notifications, truncation). Period 1h-90d and environment filters; refreshes every 10 s.
Also: `/system/workers` and the dashboard now treat a not-yet-created `workers` table as "no workers" instead of a 500.


## Added: licensing (after the dashboard)
Signed offline licences (`udi/licensing/` + `udi/platform/licence.py`, `docs/LICENSING.md`): identity, organisation binding, licensed domain(s),
environment limit, worker capacity (concurrent executions), connector entitlements, validity + grace, status. Vendor CLI (`keygen`/`issue`/`inspect`),
`GET/POST /licence`, `GET /licence/history`, migration 0010, permission `licence.manage`, Licence page + global banner. Enforced at execution start/retry
(API, schedules, triggers, scheduler process), deploy, environment/connection/user creation, test/discover/preview.
Header updated: status "after licensing".


## Added: approvals for publishing (after licensing)
Org-wide publish policy + `action=publish` requests (migration 0011: `publish_approval_policies`, `approval_requests.environment_id` nullable).
Designer: Publish -> "needs approval" -> request form -> open-request banner; Approvals page shows an Action column, publish diffs versus the last
published version, and a "Publishing a draft" policy row. Header updated: "after approvals for publishing".


## Added: schema-aware mapping suggestions (after approvals for publishing)
`udi/platform/suggestions.py`, `POST /flows/mapping-suggestions`, `SuggestPanel` in the Map step (discover both schemas -> suggestions with reasons,
confidence and warnings -> tick -> add). Header updated: "after mapping suggestions".


## Added: environment promotion (after mapping suggestions)
Configurable promotion path + optional successful-run gate, active-version/rollback semantics, preflight and promote, deployment history, detailed
version comparison, cross-environment overview, Promotion page (matrix, readiness checklist with Re-check, promote/rollback, compare, history, path editor).
Migration 0012. Header updated: "after environment promotion".


## Added: object-store adapter (after environment promotion)
`udi/object_store.py` (S3-compatible `ArtifactStore`), `build_store()` selection by environment, `python -m udi.artifacts check`, storage status endpoints and
Workers-page card, `docs/OBJECT_STORE.md`. Header updated: "after the object-store adapter". boto3 added to requirements (moto for tests).


## Added: whole execution on a Secure Agent (after the object-store adapter)
`udi/platform/agent_exec.py` (control plane), `udi/agent/execution.py` (agent), `run_flow` instruction + `POST /agent/run-report`, per-environment setting API and UI,
worker hand-off, sweeper, `python -m udi.agent runs|errors`, migration 0013 (`execution_runs.agent_id`, `last_report_at`). Docs: `docs/SECURE_AGENT.md`. Header updated:
"after whole execution on the agent".


## Added: file upload and file management (after whole execution on the agent)
`udi/files/` (detect, validate, scan, readers, service, catalog), `managed_files` connector, `/api/v1/files` (upload, list/filter/sort/page, detail, preview, download, reading
options, rescan, delete, settings), streaming `put_file/get_file` in both artifact stores, retention in the scheduler, Files page, designer file-name suggestions, permissions
`file.read/upload/download/delete`, migration 0014. Docs: `docs/FILES.md`. Header updated: "after file management".


## Added: XML connector (after file management)
`udi/connectors/xml_connector.py` (read/write/discover, registered as `xml`), XML read in the SFTP connector, agent `allowed_dirs` confinement, designer hints and option examples. Header updated: "after the XML connector".


## Added: security hardening (after the XML connector) - see docs/SECURITY.md, decisions #83-92
Server-side sessions (revocation, session lists), account lockout + unlock, password policy, OpenID Connect and SAML 2.0 single sign-on (provider administration,
enforcement with break-glass, optional account creation that cannot grant administrator), Origin check + security headers, an every-route authentication test,
`scripts/security_scan.py` (pip-audit, npm audit, bandit). Frontend: sign-in buttons, `/login/sso` landing, Single sign-on admin page, Account sessions, Users lock/unlock/sign-out-everywhere.
Migrations 0015 (sessions, lockout) and 0016 (SSO). New permission `sso.manage` (re-run `udi.platform.bootstrap` on existing databases). signxml and lxml added to requirements.
**Tested against our own mock identity providers only; not against a real Okta/Entra/Keycloak/ADFS.**


## Added: Oracle EBS connector (after security hardening) - **UNVERIFIED against a real EBS instance**, decisions #93-96, docs/ORACLE_EBS.md
`udi/connectors/ebs/` (catalogue, ISG client, `isg:` read/write, `request:` concurrent requests with a submit-once state machine), registered as `ebs`, Secure Agent destination policy,
designer option examples and connection hints. `tests/ebs_sim.py` is the authors' model of EBS, not EBS. No migration. Header of this file is unchanged until the full re-run is recorded.


## Added: performance and load testing (after the Oracle EBS connector) - docs/PERFORMANCE.md, decisions #97-101
`perf/` (engine, queue, API and upload benchmarks), `tests/test_performance_guards.py`. The load test found and this slice fixed: a connection-pool deadlock under concurrency (separate
store pool, configurable pool), N+1 queries and over-fetching on the flow and execution lists, a missing composite index (migration 0017), writes on read, an expensive uncached dashboard,
and unbounded session-row growth (scheduler housekeeping). Measured on one machine with SQLite only: not PostgreSQL, Redis, S3 or a real network.


## Added: deployment files (after performance and load testing) - docs/DEPLOYMENT.md, decisions #102-106 - **UNTESTED with Docker, Kubernetes, PostgreSQL or a CI runner**
`backend/Dockerfile` (multi-stage, runtime deps only, pinned by `requirements.lock`), `frontend/Dockerfile` + nginx template and security headers, `docker-compose.yml` (postgres, redis, migrate,
api, worker, scheduler, notifier, web), `.env.example`, `deploy/k8s/` (Kustomize: deployments, services, ingress, HPAs, PDBs, NetworkPolicy, migration Job), `.github/workflows/ci.yml` (backend, frontend,
security, postgres, compose-smoke, kubernetes-manifests), `scripts/smoke.py`, `scripts/compose_smoke.sh`, `scripts/make_lock.py`. Code changes it needed: `/readyz`, `bootstrap --seed-only`, bootstrap no longer
requires the password variable when the admin exists, `psycopg` in the requirements, requirements split. Migration: none.


## Added: databases as source, target and reference data (after the deployment files) - docs/DATABASE.md, decisions #107-114
`udi/connectors/database/` (address resolver for host/port, JDBC, Oracle TNS, ODBC and URL; read-only SQL guard; SQLAlchemy and ODBC backends; type conversion; connector with table/view/query
sources, insert/upsert/update targets with per-row rejects, keyed lookups), `udi/engine/reference.py` (lookups and exists/not-exists rules read straight from a connection), executor support for
target-side row rejects, flow validation for references, API `GET /connections/{code}/objects` and `POST /connections/{code}/query-test`, save-time validation of database settings, the Secure
Agent's destination policy for every mode. UI: database connection form (all modes, password as a write-only field), database source editor (table / view / SQL with parameters, order, Test),
target editor (write method, keys, row-error policy, replace-all), lookup editor (reference from a connection), validation rules editor (exists / not exists). New dependencies: python-oracledb,
PyMySQL, pyodbc (+ unixODBC in the image). **Verified against SQLite and Microsoft Access (ODBC) only; PostgreSQL, Oracle, SQL Server and MySQL servers were not available.**

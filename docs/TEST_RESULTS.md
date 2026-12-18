# Test Results
2026-12-18
- Backend `cd backend && python -m pytest` -> **360 passed** (full run: 359 + one brittle exact-list assertion fixed and re-run green).
  Suites: engine 31, connectors 5, API 18, jobs 18, workers 10, secrets 2, preview 22, timing 9, scheduler 13, schedules/triggers API 12,
  notifications 25 + 32, egress 6, REST 34, SOAP 15, SFTP 19, connectors-through-API 6, artifacts 13, Fusion files 24,
  **Fusion pack 38 (against the local simulator)**, Fusion API 8. Normal run time 2-3 min on this machine.
- Frontend `npm test` -> 8 passed; typecheck clean; build OK.
- Manual E2E with real processes + real Chrome: multi-process crash recovery; async execution; preview; scheduler; notifications; REST+SFTP;
  Fusion (API + worker sharing an artifact dir + the Fusion SIMULATOR: template validation, FBDI flow, job panel, package download, failing import,
  restricted viewer).

**IMPORTANT - evidence limits for Oracle Fusion:** every Fusion test runs against `backend/tests/fusion_sim.py`, a simulator the authors wrote from their
understanding of Oracle's documentation. Passing proves the connector's behaviour against that model only. No live Oracle Fusion pod was available.
Not covered at all: a real pod, real Redis, PostgreSQL, Docker images, performance benchmarks, dependency scan, cross-browser.

## Secure Agent update
- Backend full run: **401 passed** (4m30s). Agent suites: protocol 6, policy 10, auth 14, flows 11. Includes: control plane denied by egress policy vs same
  connection working via agent with the token only in agent-local secrets; crash between apply and report recovers exactly-once; hostile-control-plane policy
  attacks; forged/replayed instructions; offline fail-fast.
- Frontend: tsc clean, vitest 8 passed, vite build OK. Not covered: real network separation, PostgreSQL, browser E2E of the Agents page.
- Real Chrome E2E (real API + vite + a real enrolled agent process; run once, passed): direct test of a loopback REST connection is refused by the control plane
  (EGRESS_DENIED), the enrolment command is taken from the UI and reused token is rejected, deny-all agent shown ONLINE with 'nothing allowed', binding with secret
  references only (no password inputs), test succeeds through the agent, the token appears nowhere in the page or the DB, activity shows metadata only, revoke ->
  AGENT_REVOKED, no page errors. Caveat: the direct denial message was 'only https is allowed' (the fake target is plain http), not the loopback rule.

## Approval workflows update
- 14 new API tests (`tests/test_approvals.py`): no-policy unchanged, full cycle + single use, self-approval blocked for an administrator, 2-of-N distinct approvers,
  rejection rules, one live request per version/env, expiry, environment-scoped approvers, tenant isolation, per-version approval + promotion order, policy removal,
  notifications, tampered checksum, and a 6-thread concurrent-deploy race (exactly one deployment). Existing notification test updated for the 2 new events.
- Real Chrome E2E (real API + vite; run once, passed): admin enables a 2-approver policy; designer's deploy refused, requests approval; requester has no decide
  buttons; approver must give a reject reason; one approval is not enough; second approver approves; designer deploys; second deploy refused; request ends CONSUMED
  and the PROD deploy audit event carries the approval id. No page errors.
- Not covered: PostgreSQL concurrency (the race test ran on SQLite), multi-browser.
- Full backend run after this slice: **415 passed** (5m33s). Frontend: tsc clean, vitest 8 passed, vite build OK.

## User/role administration update
- 7 new API tests (`tests/test_users_admin.py`): permission gating and tenant isolation, scoped grant/revoke and duplicate (NULL-scope) refusal, effective-immediately
  revocation on the same token, last-administrator guard (incl. scoped admins not counting), deactivate/activate, admin reset ends sessions and is never audited with the
  password, self-service change (wrong current, same password, fresh token, old token dead).
- Real Chrome E2E (run once, passed; real API + vite): list, role matrix, create user with generated password, grant/duplicate/revoke scoped roles, restricted navigation and
  URL bounce for the new user, last-admin refusals, admin reset ends the user's live session, old password rejected, self-service change keeps the session; no passwords in
  the users/audit tables; no page errors.
- Full backend run after this slice: **422 passed** (4m37s). Frontend: tsc clean, vitest 8 passed.

## Mapping templates update
- 8 new API tests (`tests/test_mapping_templates.py`): validation collecting every problem (syntax errors, duplicates, ambiguous kinds, unsafe expression), immutable numbered
  versions with diffs and ORM immutability, permissions and tenant isolation, sample run on the real operator (rejects, keep_unmapped, 50-row cap), a flow built from a template
  executing end to end, `modified` provenance at publish, copy semantics (published definition unchanged after new version + archive), unknown references refused on save and
  publish, export/import round trip incl. rejection of an unsafe imported formula.
- Real Chrome E2E (run once, passed; real API + vite): create via UI, sample with a rejected row, invalid formula refused, apply in the Designer, edited/unchanged indicator,
  publish + deploy + run (out.csv verified on disk), new template version -> integration shown as behind, export download, archive/show archived; no page errors.
- Full backend run after this slice: **430 passed** (3m47s). Frontend: tsc clean, vitest 8 passed.


## Dashboard
- 10 new backend tests (`tests/test_dashboard.py`): success-rate rules (cancelled/in-flight excluded, partial not a success, null when nothing finished), nearest-rank percentile, series with empty buckets and hour/day bucketing, worst flows, error truncation, store cap -> `truncated`, numbers vs seeded runs (old runs and another organisation's runs excluded), environment filter and 404, empty system = nulls/zeros, environment-scoped Operator sees only TEST and gets `null` admin sections, schedules next/overdue/disabled, approvals mine vs awaiting-me, target error shown when the run's own error is empty.
- Real Chrome E2E (run once after a fix, passed, no page errors; real API + vite, REAL executions seeded first: 3 succeeded + 1 failed reading a missing file): tiles (4 runs, 75.0%, 6 records), attention list, worst/recent tables (error "file not found: missing.csv"), chart bar title, environment filter, period change, failure link opens the execution, TEST-scoped Operator sees only TEST and no admin rows. First run exposed an empty error column (fixed: falls back to the target's error).
- Users E2E re-run after the landing-page change: passed. `designer-flow.mjs` was edited for the new landing page but NOT re-run.
- Full backend run: **440 passed** (23m36s - the machine was heavily loaded; the previous run took 3m47). Frontend: tsc clean, vitest 8 passed, vite build OK.


## Licensing
- 36 new backend tests (`tests/test_licensing.py`): sign/verify round trip; any payload or signature change breaks verification; wrong key / no key / key rotation / bad trust key; 15 invalid-field cases refused at issue time; garbage, oversized and wrong-format artifacts; state boundaries incl. grace; exact-match domain rule (not a suffix trick); vendor CLI round trip incl. refusal to overwrite a private key and to issue without an explicit domain choice; `from_env` defaults (enforcement ON). Through the real API with enforcement on: unlicensed refusals vs reading/installing, install rules (forged signature, wrong organisation, expired, duplicate, older) with the artifact never echoed or audited, permission split (Designer sees status, cannot install), environment limit, domain, connector entitlement (create/test/preview/run), worker capacity freeing up, grace then expiry then renewal, tampered DB row -> INVALID, licence for another organisation not honoured, enforcement-off mode, append-only records, run-now and the scheduler process.
- Real Chrome E2E (enforcement ON, licences issued by the real vendor CLI, run once after two test-script fixes; no page errors): banner and refusals with no licence, garbage and forged-key licences rejected, genuine licence installed from a file, details and 3/3 environment usage, 4th environment and unlicensed `rest` connection refused, user outside the licensed domain refused, entitled csv integration ran (SUCCEEDED), renewal without csv installed (expiry banner, usage warning), run refused with the reason in the designer, history, Designer role sees status without the install form; the licence text appears nowhere in the audit table.
- Dashboard E2E re-run after the orchestrator patch (enforcement off): passed. The other patched orchestrators (agents, approvals, async, connectors, fusion, mapping templates, notifications, preview, scheduler, users) were syntax-checked but NOT re-run.
- Full backend run: **476 passed** (16m45s; machine slow). Frontend: tsc clean, vitest 8 passed, vite build OK.


## Approvals for publishing
- 12 new backend tests (`tests/test_publish_approvals.py`): no policy = unchanged; full cycle request -> approve -> publish -> approval consumed, publish audit names the approval, next draft needs its own; N distinct approvers, same approver twice, rejection (comment required) ends it and frees the slot; draft edit cancels the open request but an identical save does not; a draft tampered with directly in the database can be neither approved nor published under the old checksum (and the refused publish does not consume the approval); permissions (Designer cannot set the policy, a DEV-scoped administrator cannot, a PROD-only approver cannot decide, a Viewer cannot request); one live request per draft, environment rejected for publish, invalid drafts refused at request time; expiry; publish approval does not satisfy a deploy approval; listing/dashboard "awaiting me"/no notification crash for environment-less events; two concurrent publishes of one approval -> exactly one succeeds; administrators cannot approve their own request.
- Real Chrome E2E (run twice - the second after tidying two print statements in the script; no page errors): policy set in the UI (2 approvers), designer refused then requests approval, repeat publish blocked while pending, approver sees the publish request with its diff, one approval is not enough, requester has no Approve button, a draft edit voids the request (CANCELLED), re-request + two approvals, designer publishes (request CONSUMED 2/2); the server's publish audit event carries the approval id. The draft edit step calls the same API as the designer's Save rather than editing in the canvas.
- Deploy-approval E2E re-run after the Approvals page change: passed (unchanged script).
- Migration 0011: upgrade, downgrade 0010, upgrade, `alembic check` clean.
- Full backend run: **488 passed** (4m53s). Frontend: tsc clean, vitest 8 passed, vite build OK.


## Re-run of every older E2E script (after licensing and publish approvals; 2026-12-18)
All run in real Chrome against the current build (real API + vite), one at a time:
- **Passed first time, no page errors:** agents, connectors, fusion, mapping templates, notifications, scheduler, users (each also re-checked its own server-side assertions, e.g. agent token never on the page, no passwords in users/audit tables).
- **Failed because of the SCRIPTS, not the product, then passed after fixing them:**
  - `async-execution.mjs` and `preview.mjs` clicked an integration link straight after sign-in; since the dashboard became the landing page they now open Integrations first.
  - `designer-flow.mjs` used `getByLabel("Connection")`, which since the connector-options field was added matches two elements; it now uses `getByLabel(/^Connection/)`. It has no orchestrator: it was run through a throwaway launcher (API :8000 + vite, bootstrap admin `e2e-admin-password-1`, `UDI_LICENCE_ENFORCEMENT=off`). Result: bad password refused, connection saved/tested, secret-looking setting rejected, nodes dragged and wired, server validation, invalid draft reported and publish blocked, publish, deploy, run SUCCEEDED, `joined.csv` contents correct. Its three browser console lines are the deliberate 401/422 responses the script provokes.
- The licence, dashboard, publish-approvals and deployment-approvals E2Es were already run in their own slices.
- Not covered: only Chrome (no Firefox/Safari), a single machine, SQLite (no PostgreSQL/Redis), a simulated Oracle Fusion.


## Schema-aware mapping suggestions
- 29 new backend tests (`tests/test_suggestions.py`): tokenising (camelCase, acronyms, separators); each naming tier with its reason and band; 7 look-alike pairs that must NOT match (`created_at`/`updated_at`, `customer_id`/`customer_name`, `billing_address`/`shipping_address`, `id`/`customer_id`, ...); partial overlap only as "low"; synonyms; one-to-one assignment with deterministic tie-break; existing mappings left alone; unmatched required targets / unused sources; type families; every conversion formula executed through the REAL expression engine to prove it yields the right value; impossible and unknown-type pairs; honest warnings (a risky conversion is never "high"); unusable field names; limits; suggested mappings run through the real map operator into the target shape; endpoint permissions and validation; and real CSV schema discovery -> suggest -> sample run through the API.
- 3 new frontend unit tests for the upstream/downstream context rules (pass-through steps, earlier Map output names, refusal across join/route/branches/no connection).
- Real Chrome E2E (run once, passed, no page errors; real CSV schemas, real run): suggestions for 4 of 5 target fields with reasons/confidence, a lossy-conversion warning (`int(salary)`: "decimals are dropped"), unmatched target and unused source listed, unticking one row, applying 3 mappings, a second pass that leaves mapped targets alone and offers only the remainder, then Save/Publish/Deploy/Run SUCCEEDED with the output file checked (`1,Ann,,5000,` / `2,Bob,,4000,`; Department blank because it was unticked); a target that does not exist gives a clear reason; a Viewer is not offered the button.
- Mapping-templates and designer-flow E2Es re-run because the Map properties panel changed: both passed (designer-flow with no browser errors).
- Full backend run: **517 passed** (5m39s). Frontend: tsc clean, vitest 11 passed, vite build OK.


## Environment promotion
- 13 new backend tests (`tests/test_promotion.py`): default vs custom path replacing the hardcoded order (and the deploy endpoint honouring it); path permissions (Designer and a DEV-scoped administrator refused; unknown/duplicate/too-short paths rejected); environments outside the path; preflight listing blockers and promote refusing until they clear (order, connections not configured for the target, draft versions, environment-scoped permissions); promotion leaves every connection configuration byte-identical; the successful-run rule blocking promote AND the plain deploy endpoint; rollback making the older version really active (verified through an unpinned schedule's run), note required, history flags; approval needed/pending/ready and consumed by promote, and an older previously deployed version approvable for rollback; node/config-level comparison; overview matrix incl. "stage ahead of the next" and environment-scoped visibility; licence lapse blocking in the checklist and the action.
- Real Chrome E2E (run to completion after fixing one UI bug it found: the success banner was cleared by the history reload; and adding a "Re-check" button it showed was needed): matrix, TEST-before-DEV blocked by order, DEV then TEST promoted, PROD blocked because no connection is configured there, allowed with a warning once configured with TEST's settings (server confirms promotion left the configs alone), v2 promoted through all stages, rollback of v1 into PROD refused without a note and then done (record has `rollback=true`), compare shows the changed mapping expression, the successful-run rule blocks v3 (also via the plain deploy endpoint) until a real DEV run succeeds, a Viewer sees matrix/history but no controls; no page errors.
- Full backend run: **530 passed** (5m47s). Frontend: tsc clean, vitest 11 passed, vite build OK.

## Full re-run of every real-Chrome script after promotion (2026-12-18)
agents, approvals, async, connectors, dashboard, designer-flow, fusion, licence, mapping templates, notifications, preview, publish approvals, scheduler, suggestions, users: all passed (designer-flow: only its three deliberate 401/422 console lines).
- **agents** first failed repeatedly. Cause (confirmed from server logs): a race in the SCRIPT. It clicked "Test connection" within milliseconds of "Save", while the form was still busy, so no request was sent; separately, the on-screen result notice disappears within a second because the page reloads its list after a test. No product code on that path changed. The script now waits for the save to settle, retries the click if no request was sent, and reads the API's own answer instead of the transient notice. After the fix: 8 consecutive passes.

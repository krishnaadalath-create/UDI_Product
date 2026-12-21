# Oracle E-Business Suite connector (`ebs`)

> **UNVERIFIED against a real EBS instance.** None was available. Everything below was tested against a simulator written by the authors from Oracle's documented
> conventions (`backend/tests/ebs_sim.py`). A passing test shows the connector behaves correctly against that model, **not** that the model matches your EBS release.
> Expect to adjust the action catalogue (connection setting `catalog_overrides`) on first contact; that is why every URL, envelope and field name is data, not code.

## What EBS offers, and what this connector does with it

EBS (R12.x) has no single public API. Customers expose PL/SQL packages and concurrent programs as REST services through **Oracle Integrated SOA Gateway (ISG)**, and each
installation deploys different services under different aliases. UDI therefore does not know your services; you name them.

| Object | Direction | Meaning |
|---|---|---|
| `isg:<service>/<operation>` | read | Call the operation (HTTP POST, ISG envelope) with `input` parameters; the answer's collection becomes the records |
| `isg:<service>/<operation>` | write | One call per record (`record_param` wraps the record in a named parameter) or one per chunk (`batch_param`) |
| `request:<APPLICATION>.<PROGRAM>` | write (finalize) | After all data is staged, submit **one** concurrent request and poll it to completion; the records themselves are not part of it |

**Not supported:** direct SQL against EBS tables (use the `database` connection for open-interface staging tables), form/OAF screen automation, EBS Business Events,
Oracle Application Server SOA suites, and reading concurrent-request logs/output (the log stays in EBS: *View Requests*).

### The usual open-interface pattern

1. **Flow A:** source -> map -> `database` target writes the interface table (e.g. `OE_HEADERS_IFACE_ALL`).
2. **Flow B:** any source (an empty file is fine) -> `ebs` target `request:ONT.OEOIMP` runs the import program and waits for its status.

They are two flows because a flow has no ordering between its targets; chain them with a schedule or trigger. (This is a limitation, listed in KNOWN_ISSUES.)

## Connection settings

`base_url` (https://host:port), `auth_type` (basic | bearer | oauth2_client_credentials | api_key) with credentials as **secrets**, the ISG `RESTHeader` fields
`responsibility`, `resp_application`, `security_group` (default STANDARD), `nls_language` (default AMERICAN), `org_id`, `request_service` (the alias of the
concurrent-request wrapper, below), `catalog_overrides` (JSON), `test_path` (default `/webservices/rest/`), `timeout_seconds`, `max_retries`, `rate_limit_per_second`,
`ca_bundle`/`verify_tls`. Connection test: 401/403 means the credentials were rejected; any other answer below 500 means the listener, TLS and routing work (EBS has no ping;
set `test_path` to a real service URL for a stronger check). The same egress policy as every outbound connector applies (private addresses need an operator opt-in), and
the connection can be bound to a **Secure Agent**, which is the normal way to reach an on-premises EBS (the agent's policy checks the `base_url` host).

## The action catalogue (all `verified: false`)

| Action | Default | Notes |
|---|---|---|
| `isg.call` | `POST /webservices/rest/{service}/{operation}/`, body `{"<operation>_Input": {"RESTHeader": {...}, "InputParameters": {...}}}`, answer `OutputParameters` with `X_RETURN_STATUS` (S = success) and `X_MSG_DATA` | EBS APIs report business failure **inside an HTTP 200**; a status other than S is an error (`EBS_API_ERROR`, retry-safe: nothing was applied). Set `status_path` to null if your service has no status field. |
| `request.submit` | `POST /webservices/rest/{request_service}/submit_request/` with `P_APPLICATION`, `P_PROGRAM`, `P_DESCRIPTION`, `P_ARGUMENTS` -> `X_REQUEST_ID` | **Assumes a customer-deployed ISG wrapper** around `FND_REQUEST.SUBMIT_REQUEST`: Oracle does not expose submission over REST out of the box. Parameter names are placeholders. |
| `request.status` | `POST .../get_request_status/` with `P_REQUEST_ID` -> `X_PHASE_CODE`, `X_STATUS_CODE`, `X_COMPLETION_TEXT` | Phase C = completed; status C normal, G warning, E error, X terminated, D cancelled; anything else is still running. All overridable (`statuses`, `final_phases`, `response`). |

Override example (a different alias and answer field): `{"request.submit": {"path": "/webservices/rest/{request_service}/xx_submit/", "response": {"request_id_path": "OutputParameters.REQ_ID"}}}`.
Overrides may change paths (only absolute paths: no host, no `..`), methods, bodies, envelopes and response/status maps; an unknown action or key is refused. Runs record the catalogue version and the override digest.

## Read options

`input` (operation parameters), `records_path` (default `OutputParameters`), `flatten` (default true: nested objects become dotted columns such as `SHIP.CITY`, `@`-annotations
such as `@xmlns` are dropped, a repeated structure inside a record stays a JSON string), `page_size` and `pagination: {offset_param, limit_param}` (the operation's **own**
paging parameters; without them the whole answer is read in one call and a resumed run skips what it already delivered). The collection is found automatically when it is the only
structured value beside EBS `X_*` output fields; if several candidates exist the read stops and asks for `records_path` (it never guesses which is the data).

## Write behaviour and what "exactly once" means here

EBS APIs are not idempotent, so the connector keeps its own progress in the artifact store (shared by all workers):

* A chunk marker is `done` after the chunk is applied; re-running a chunk is a no-op and `reconcile` reports it.
* In per-record mode the marker advances after every record, so a failure at record 3 of 4 resumes at record 3 (tested), and a business error reports how many records were already applied.
* An `intent` marker is written **before** each call. If the process dies, or the call ends in a way that does not show whether EBS applied it (timeout, 5xx, connection loss),
  the next attempt refuses to guess: `UNCERTAIN_SUBMISSION` tells the operator to check the data in EBS; `on_uncertain=resubmit` is an explicit operator decision.
* A definitive refusal (HTTP 4xx, or `X_RETURN_STATUS` not S) withdraws the intent: nothing was applied, retrying is safe.

Concurrent requests use the same discipline as the Fusion load: `intent` is written before submitting; the request id is persisted; a retry **polls the same request**
(never submits a second one); a finished request's recorded outcome is re-reported. Options: `arguments` (list of simple values, becomes argument1..N), `description`, `poll_interval_seconds`,
`timeout_seconds` (the request keeps running in EBS; retrying resumes polling), `warning_policy` (`fail` default | `allow`), `on_uncertain`. Exceptions and notifications carry
statuses and ids only; the program's completion text (which can contain business data) is kept in the run's artifacts.

## What was tested

`backend/tests/test_ebs.py` (22 tests, all against `ebs_sim.py`): object-name and catalogue-override validation (no host/`..`/unknown keys; nothing claimed as verified); configuration problems without
leaking credentials; connection test (bad credentials vs working listener); read (collection unwrapping beside status fields, single rows, flattening, `@xmlns` dropped, the REST header, paging and cursor resume, ambiguous answers);
write (chunk idempotency, partial-failure resume, `record_param`/`batch_param`, business errors inside a 200, ambiguous failure -> UNCERTAIN and never blindly repeated, definitive rejection safe to retry);
requests (submit once, poll, outcome recorded and re-reported, error/warning/terminated policies, timeout then resume, every uncertain-submission case, transient poll errors, missing alias, override adapting to another installation);
an end-to-end flow through the real engine (CSV -> map -> EBS, exactly once, re-run applies nothing); the Secure Agent's destination policy.

**Not tested:** a real EBS instance (any release), real ISG service deployments, ISG token authentication, TLS against a real EBS listener, the concurrent-request wrapper's real parameter
names, very large collections, EBS-side limits/timeouts, or the Secure Agent against a real on-premises network.

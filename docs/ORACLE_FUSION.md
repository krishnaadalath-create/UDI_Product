# Oracle Fusion connector pack

## Read this first: what is and is not verified
UDI's Fusion pack was built and tested **without access to an Oracle Fusion environment**. The endpoint paths, request bodies,
status vocabularies and response shapes were written from Oracle's published documentation as understood by the authors, and
tested against a local **simulator that the authors wrote from the same understanding** (`backend/tests/fusion_sim.py`).
A passing test therefore shows the connector is correct *against that model*. It does **not** show the model matches your pod.

Because of this the pack is configuration-driven: every Fusion interaction is an *action* in a versioned catalogue
(`udi/connectors/fusion/catalog.py`) that a connection can override. Each action is marked `verified: false`. Every run records
the catalogue version and an override digest in its result, so you can always tell what was used.

**Before relying on this in production, validate on a non-production pod** with the checklist at the end.
The least certain parts are marked BEST EFFORT in the catalogue: the HCM Data Loader (HDL) submission/status/messages resources.

## What it does
One logical `fusion` connection (base URL, auth, optional catalogue overrides) with several integration actions, selected by the
object prefix in a flow node:

| Object | Direction | Action |
|---|---|---|
| `rest:<path>` | source / target | Fusion REST resources: `limit`/`offset` paging with `hasMore`, `q`, `fields`, `orderBy`, `onlyData`; create / upsert (`Upsert-Mode` header) |
| `bip:<report path>` | source | BI Publisher report through the `ExternalReportWSSService` SOAP service (csv or xml output, parameters) |
| `fbdi:<TEMPLATE>@<version>` | target | Generate the FBDI zip, validate, upload to UCM, submit the import job (ERP Integrations `importBulkData`), poll ESS, capture ids/errors |
| `hdl:<TEMPLATE>@<version>` | target | Generate HDL `.dat` zip, upload to UCM, submit the data-set load, poll, capture messages |
| `ess:submit` | target | Submit and poll an ESS job (`submitESSJobRequest`), no data |

## Templates (FBDI / HDL)
UDI does not ship Oracle's templates (release-specific, licensed). You define a **template**: the files, columns (name, type,
required, max length, allowed values), and the import settings (UCM account, job name, parameter list, job options).
Create it from the *Fusion templates* page (or `POST /api/v1/fusion/templates`). Versions are **immutable**: saving again creates
the next version. A flow must name an explicit version (`fbdi:AP_INVOICES@2`) so a published flow cannot change behaviour silently.
Formats produced: FBDI = one CSV per interface table, no header row, UTF-8, dates `YYYY/MM/DD`, booleans `Y/N`, standard CSV
quoting. HDL = `METADATA|Object|cols…` then `MERGE|Object|values…` (or `DELETE`), `|` and line breaks rejected.
Validation happens per record (row + column reported, values never echoed) and again on the finished zip.

## Reliability model (why a slow external job is safe)
* Chunks are **spooled** to the shared artifact store (`UDI_ARTIFACT_DIR`, must be a shared volume for multi-worker setups).
  Re-writing a chunk is a no-op; any worker can finish another worker's run.
* The job is submitted **once**, in the target's finalize step, after every chunk is checkpointed.
* Progress is persisted in phases (`intent` -> `submitted` -> `completed`). A retry **polls the existing job** and never resubmits.
* **Ambiguous submissions**: if the process dies, or Fusion's reply is lost (5xx/timeout/no job id), nobody knows whether the job
  exists. UDI then fails with `UNCERTAIN_SUBMISSION` naming the file; an operator checks *Scheduled Processes*. A definitive
  rejection (4xx) withdraws the intent and a retry is safe. `on_uncertain: "resubmit"` is an explicit operator override.
* A **failed import is final** for that run (the rejected data belongs to the run): retry re-reports the failure; fix the data and run again.
* `warning_policy` (default `fail`): an ESS `WARNING`, or a `SUCCEEDED` job whose log contains error lines, is treated as a failure.
  Set `succeed` to record it as outcome `warning` instead.
* Poll timeout (`timeout_seconds`, default 3600) raises a retryable `JOB_TIMEOUT`; the job keeps running in Fusion and a retry resumes polling.
* Pause/cancel are not observed while polling; use a sensible `timeout_seconds`.

## Results and data protection
Per target, the run stores `fusion-state.json`, `fusion-result.json`, the uploaded zip (byte-identical) and the job log as artifacts.
Job ids, status, row counts and **error counts** are visible to anyone who can read the execution. Error *text*, logs and the
uploaded file can contain business data, so they require `execution.view_payload`; downloads are audited, served as attachments
with `nosniff`/`no-store`. Exceptions, notifications and audit records carry ids and counts only. Fusion server error `detail`
is excluded unless the connection sets `error_detail=true`.

## Connection settings
`base_url` (https), `api_version` (default `11.13.18.05`), `auth_type` = `basic` | `bearer` | `oauth2_client_credentials`
(+ `username`/`password`, `token`, or `token_url`/`client_id`/`client_secret`/`scope` - secrets go in the write-only secrets field),
`test_path`, `catalog_version`, `catalog_overrides` (JSON), `timeout_seconds`, `max_retries`, `rate_limit_per_second`, `error_detail`.
JWT-assertion/mTLS OAuth variants are not implemented. Outbound policy: see `docs/CONNECTOR_SDK.md` (private pods/networks need
`UDI_ALLOW_PRIVATE_CONNECTORS=1`; overrides cannot leave the configured host).

## Catalogue overrides
```json
{"erp.import_bulk": {"body": {"NotificationCode": "30", "CallbackURL": null}},
 "ess.status":      {"response": {"status_path": "items[0].RequestStatus"},
                     "statuses": {"ok": ["SUCCEEDED"], "warning": ["WARNING"], "error": ["ERROR", "CANCELLED"]}}}
```
`null` removes a key; objects are merged; `path` must be a plain absolute path (no scheme/host/`..`); placeholders are `{name}`.
Actions: `erp.upload_ucm`, `erp.import_bulk`, `ess.submit`, `ess.status`, `ess.details`, `bip.run_report`, `hdl.submit`, `hdl.status`, `hdl.messages`.

## Known limitations
* Not verified against a live pod (see top). HDL actions are best-effort.
* Chained/child ESS jobs are not followed: only the job id returned by the submit call is polled. Configure `JobName`/options per Oracle's guidance.
* FBDI multi-file packages are supported (`file_field`), but UDI does not know Oracle's cross-file rules (e.g. header/line integrity): validate those in your flow.
* UCM upload size is bounded by `max_package_mb` (default 500) and by what Fusion accepts in one REST call.
* Spool and results live in the artifact store; there is no retention/cleanup job yet. No object-store (S3/OCI) adapter yet.
* No Secure Agent: pods reachable only on a private network need the egress opt-in.

## Validation checklist for a real (non-production) pod
1. Connection test with your auth; fix `test_path` if the default resource is not enabled for your user.
2. `rest:` read of a small resource (confirm `items`/`hasMore`/paging); read a BIP report you own (confirm `reportBytes` shape and SOAP action).
3. Create a one-row FBDI template for a harmless interface; run it. Compare the request in the run's `fusion-result.json` with Oracle's docs.
4. Check Scheduled Processes: file name, job, parameters. Check `ess.status` values and fix `statuses` overrides if your pod differs.
5. Force an error (bad data) and confirm the log is retrieved and the error lines extracted (`error_patterns`).
6. HDL: confirm the submit resource/fields and status codes; override `hdl.*` actions as needed.
7. Test a worker kill during polling: the job must not be resubmitted. Review `UNCERTAIN_SUBMISSION` handling with your operators.

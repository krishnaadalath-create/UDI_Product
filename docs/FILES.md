# Uploaded files: upload, validation, detection, scanning, retention and use in integrations

Files page (`/files`) and API (`/api/v1/files`). Integrations read an uploaded file through a connection of type **`managed_files`**
(no settings; create it and give it an (empty) configuration for each environment).

## What is accepted
Allowlist, decided from the NAME and the CONTENT (never the client's Content-Type): `.csv .tsv .txt` (delimited text), `.json`, `.jsonl/.ndjson` (JSON Lines),
`.xml`, `.xlsx`. Refused: legacy `.xls`, macro workbooks (`.xlsm`, or an `.xlsx` containing `vbaProject.bin`), archives, executables, scripts, html/svg, images, pdf, and anything whose
content does not match (an `.csv` that is really an executable, a web page, a zip). A double extension (`report.csv.exe`) is judged by its LAST extension.
Other checks: empty files; NUL/binary content; workbooks that are not workbooks, contain unsafe part names or embedded executables, or are zip bombs (expansion over 1 GiB or 200x);
XML with a DTD or entities (XXE and entity-expansion attacks) is refused; malformed JSON/XML is refused. Nothing refused is ever stored; the audit records only a reason code.

## What is detected (and can be overridden)
| | Detection | Override |
|---|---|---|
| Encoding | BOM; strict UTF-8; else Windows-1252 (with a warning); NUL bytes = binary, refused | encoding |
| Delimiter | `, ; Tab |` by field-count consistency over the first 60 lines (quotes respected) | delimiter |
| Header | first row text vs numbers below; duplicate or empty header names are **reported** (status NEEDS_REVIEW), never silently renamed | header yes/no |
| Types | integer / number / boolean / date / datetime / string from a sample; leading zeros stay text; `NA` is NOT a null | (null tokens) |
| Nulls | default tokens: empty, `NULL`, `null`, `N/A`, `n/a`, `#N/A` | null tokens |
| Excel | sheets listed (hidden ones noted), first visible sheet used | sheet |
| JSON | array, wrapped array (`result.items`), JSON Lines; nested objects become dotted columns, lists stay as JSON text | record path |
| XML | the most frequent repeating child element is the record; attributes are `@name` columns, nesting is dotted, repeated children `name[2]` | record element |
Detection reads a bounded sample (first MiB / 2000 rows) so size does not affect its cost; rows are counted by streaming (skipped above 256 MB, with a note).
A JSON array over 64 MB is refused (convert it to JSON Lines).

## What is stored per file
Original filename (cleaned for display only), stored object reference (generated from ids: `uploads/<org>/<env>/<id>/data`; the client's name never reaches a path), type, size, SHA-256,
upload timestamp, uploader, detected schema and options, processing status, scan result, retention. Statuses: `READY`, `NEEDS_REVIEW` (usable once its reading options fix the problem),
`QUARANTINED` (scan failed or could not verify), `DELETED`, `EXPIRED`. The record outlives the bytes.

## Large files and storage
Uploads are streamed to disk in blocks with a hard size cap (`UDI_UPLOAD_MAX_MB`, default 200) and stored with a streaming copy, never fully in memory; on S3 this uses multipart transfer. Oversized
requests are refused before their body is read, and an upload that does not declare its length is refused (411). The bytes live in the artifact store (local directory or S3-compatible object store, see OBJECT_STORE.md).
Every read (download, preview, integration run) verifies the SHA-256 recorded at upload; altered bytes are refused before a single byte is sent.

## Malware scanning (integration point)
`UDI_SCAN_BACKEND=none|clamd` (`UDI_CLAMD_HOST`, `UDI_CLAMD_PORT`, `UDI_CLAMD_TIMEOUT`): ClamAV's INSTREAM protocol, streamed. An infected file is refused outright (nothing stored). With
`UDI_SCAN_REQUIRED=1` the policy **fails closed**: no scanner, an unreachable scanner or an inconclusive answer leaves the file QUARANTINED (not downloadable, not usable); "Scan again" releases it when the scanner is back.
Without it, an unscanned file is accepted but visibly marked "not scanned" / "scan failed".

## Retention and deletion
Per file (default `UDI_UPLOAD_RETENTION_DAYS` = 90, maximum `UDI_UPLOAD_RETENTION_MAX_DAYS`). The scheduler deletes the bytes of expired files (status EXPIRED). Users with `file.delete` can delete earlier. There is no legal-hold feature.

## Permissions (environment-scoped)
`file.read` (list, metadata, schema), `file.upload` (upload, change reading options, rescan, retention), `file.download`, `file.delete`; preview uses the existing `data.preview`.
Defaults: Administrator all; Designer read+upload (+preview); Operator read+upload+download; Viewer read. Existing databases: run Alembic 0014 and re-run `udi.platform.bootstrap`.

## Using a file in an integration
Source node: connection type `managed_files`, object `employees.csv` (the MOST RECENT usable upload with that name in the environment) or `#<file id>` (exactly that file). A restartable read is pinned
to the file it started on (the cursor carries the file id), so a newer upload cannot change a resumed run. Files that need review or are quarantined, deleted or expired fail the run with the reason.
`managed_files` connections cannot be used by an execution on a Secure Agent (the files live in UDI).

## Download safety
Served as `application/octet-stream`, `Content-Disposition: attachment` (quoted ASCII fallback + RFC 5987 name), `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, a sandboxing CSP: a browser never renders an upload.
The file is the original bytes; if you open a downloaded CSV in a spreadsheet, cells starting with `=`, `+`, `-` or `@` are interpreted as formulas by the spreadsheet (CSV injection): UDI does not alter uploaded content.

## Limits (honest list)
* Detection and validation run synchronously in the upload request (bounded by the sample size and the row-count streaming pass), not as a background job.
* Scanning needs a reachable ClamAV daemon; verified only against a fake `clamd` that speaks the INSTREAM protocol, never against a real ClamAV.
* No SFTP ingestion INTO managed storage: SFTP files are read directly by the SFTP connector in a flow.
* No folder structure, tags or sharing between environments; a name groups uploads into versions within an environment.
* Excel: only `.xlsx`; formulas show their cached values; merged cells and multi-row headers are not interpreted.
* Type detection is from a sample; a later row can still contradict it. Dates other than ISO are left as text.

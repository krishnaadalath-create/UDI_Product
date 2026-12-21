# Connector SDK

A connector is a class implementing `udi.sdk.Connector`. The engine never assumes a capability: it reads `Capabilities`.

## Interface (`udi/sdk/__init__.py`)
| Method | Purpose |
|---|---|
| `capabilities()` (classmethod) | Declares read/write, schema discovery, pagination, bulk, upsert, transactions, idempotency (= supports `reconcile`), auth methods, secure-agent compatibility |
| `validate_config(config) -> list[str]` | Problems with the (secret-merged) settings; empty = valid |
| `test_connection()` | Raise `ConnectorError` on failure |
| `discover_schema(object, options)` | `ObjectSchema` of fields and inferred types |
| `read(object, batch_size, cursor, options)` | Generator of `RecordBatch` (streaming; never the whole data set) |
| `prepare_write(object)` | Called once before streaming (DDL/permission checks outside any open read) |
| `write(object, records, idempotency_key, options)` | Write one chunk; returns `WriteResult` |
| `reconcile(object, idempotency_key)` | `True` applied / `False` not applied (safe to retry) / `None` cannot tell. Called before every write when `idempotency=True` |
| `finalize_write(object, options)` | Called once after ALL chunks are durable; must be idempotent (resumed runs call it again) |
| `get_metadata()`, `close()` | Metadata, release resources |

`ConnectorError(message, code, retryable)`: `retryable=True` lets the engine retry the chunk; everything else fails the target
(other targets continue). Error messages must never contain credentials or record data.

## Delivery contract
At-least-once, made effectively-once by: per-chunk idempotency key `run:target:seq`, `reconcile()` before write, checkpoint only
after a confirmed write. Connectors with no read-back (REST, SOAP) cannot reconcile; they must therefore either make replays safe
(idempotency header / duplicate-status handling) or refuse to retry a partially applied chunk (`PARTIAL_WRITE`).

## Outbound security (all network connectors)
`udi/sdk/egress.py` is mandatory for any connector that opens a socket: loopback, link-local (incl. cloud metadata), multicast,
reserved are always denied; private ranges denied unless the operator sets `UDI_ALLOW_PRIVATE_CONNECTORS=1`; plain http denied
unless `UDI_ALLOW_HTTP_CONNECTORS=1`; `UDI_CONNECTOR_ALLOWED_HOSTS` restricts to listed hosts/suffixes; dev/test only:
`UDI_ALLOW_LOOPBACK_CONNECTORS=1`. The policy is process configuration, never connection settings. The name is resolved ONCE and
the validated address is the one connected to (`http_common.SafeHttp` pins the IP and verifies TLS against the hostname via SNI;
SFTP connects to the validated address). Redirects are off by default, re-validated per hop when on.

## Built-in connectors
| Type | Read | Write | Notes |
|---|---|---|---|
| xml | yes (auto-detected or chosen record element; attributes `@a`, nesting `a.b`, repeats `a[2]`; streaming) | yes: chunks stored as atomic parts keyed by idempotency key, assembled into ONE well-formed document at `finalize_write` (overwrite or append) | local directory (`base_dir`), path-traversal guarded; DTDs/entities forbidden (XXE, entity bombs); invalid XML characters replaced with U+FFFD |
| csv / json / excel | yes | csv only | local directory (`base_dir`), path-traversal guarded |
| database | yes | yes (atomic ledger in the same transaction => exact reconcile) | identifiers by reflection, never interpolated |
| rest | yes | yes | see `udi/connectors/rest_connector.py` docstring: auth (basic/bearer/api_key/OAuth2 client-credentials), offset/page/cursor/next-url/link-header pagination, `Retry-After` aware retries, rate limit, idempotency header, path templates (URL-encoded), same-origin guard on API-provided links |
| soap | yes | yes | SOAP 1.1/1.2, WS-Security UsernameToken, defusedxml (no XXE/entity bombs), WSDL used only to list operations; no MTOM/WS-Addressing/signing |
| sftp | yes (csv/tsv/jsonl/json/xlsx/xml, globs) | csv | host key MUST be pinned; password or private key; confined to `base_dir` incl. server realpath; ledger-based writes; atomic `.part` -> rename via `finalize_write` |

## Writing a new connector
1. Subclass `Connector`, set honest `Capabilities`. 2. Never log or raise with secrets/data. 3. Stream. 4. If you open a socket use
`egress.get_policy().resolve()` and connect to the returned address. 5. Register in `udi/platform/registry.py`. 6. Add contract
tests (see `tests/test_sftp.py`, `tests/test_rest.py` for the pattern: a real local server, fault injection, security cases).

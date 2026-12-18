# Licensing

UDI enforces a **vendor-signed licence** per organisation. It is verified **offline** (no call home).

## What a licence contains (all signed; none hardcoded in the product)
| Field | Enforced how |
|---|---|
| `licence_id`, `licensee` | identity, shown in the UI and audit |
| `org_code` | must equal the organisation's code, or the licence is `INVALID` (ORG_MISMATCH) |
| `domains` | new users' e-mail domain must match exactly (`acme.com` does NOT cover `sub.acme.com` or `evil-acme.com`); `*` = any |
| `max_environments` | creating an environment beyond it is refused |
| `worker_capacity` | maximum **concurrent executions** (QUEUED + RUNNING) for the organisation; a new start/retry beyond it is refused until one finishes. See "Honest scope" |
| `connectors` | connector types allowed (`*` = all). Enforced when creating a connection, testing/discovering, previewing, and starting an execution (every connection the integration uses) |
| `not_before`, `not_after`, `grace_days` | `NOT_YET_VALID` -> `ACTIVE` -> `GRACE` (still entitled) -> `EXPIRED` |

States: `UNLICENSED`, `INVALID`, `NOT_YET_VALID`, `ACTIVE`, `GRACE`, `EXPIRED`. Entitlements apply in `ACTIVE` and `GRACE` only.
With no usable licence the following are refused (HTTP 403, `LICENCE_REQUIRED`): start/retry executions (API, schedules, triggers, the
scheduler process), deploy, create environments/connections/users, test/discover/preview. Reading, designing, and installing a licence keep working,
so an expired customer can always install a renewal.

## Artifact
`UDI-LIC1.<base64url(payload JSON)>.<base64url(Ed25519 signature over those exact bytes)>`. The signature is checked over the received bytes
before the payload is parsed. The product holds only PUBLIC keys; several may be trusted at once (key rotation).

## Vendor side (EdvenswaTech) - never on customer systems
```
python -m udi.licensing keygen --out vendor_keys/            # licence_private.key (KEEP SECRET, refuses to overwrite) + licence_public.key
python -m udi.licensing issue --key vendor_keys/licence_private.key --org-code acme --licensee "Acme Corp" \
    --domain acme.com --environments 3 --workers 4 --connectors csv,rest,fusion --days 365 --grace-days 14 --out acme.lic
python -m udi.licensing inspect --pub vendor_keys/licence_public.key acme.lic      # verify offline and print
```
`issue` requires `--domain` or an explicit `--any-domain`. No vendor private key exists in this repository or the product.

## Customer side
1. Give the installation the vendor PUBLIC key: `UDI_LICENCE_PUBLIC_KEYS=<base64 key>[,<second key>]` or `UDI_LICENCE_PUBLIC_KEY_FILE=<file>`.
2. Enforcement is **ON by default** in `udi.api.main` and `python -m udi.scheduler`. `UDI_LICENCE_ENFORCEMENT=off` disables it (development only);
   the UI then shows a persistent "enforcement is switched OFF" banner. Without a trusted key nothing can be installed.
3. Run `python -m udi.platform.bootstrap ...` again on existing databases (adds the `licence.manage` permission to Administrator) and
   `alembic upgrade head` (migration 0010).
4. Administrator: **Licence** page -> paste or upload the licence -> Install. History is kept (append-only); the newest install is in force.

## Install rules
Signature must verify; org must match; a licence id can be installed once; a licence issued BEFORE the current one is refused (OLDER_LICENCE);
an already-expired one is refused. Rejections are audited with a reason code only - never the licence text. The artifact is never returned by any API.
The stored artifact is re-verified on every check, so editing the database row (e.g. raising a limit) just makes the licence `INVALID`.

## Honest scope / limits
* **Worker capacity** is enforced as concurrent executions per organisation at admission time, not as a count of worker processes. Workers are shared
  infrastructure with no organisation identity, so the number of `python -m udi.worker` processes cannot be limited per licence; the Licence page shows
  how many are alive. Resuming a paused run and the worker's own claim of an already-queued run are not re-checked.
* **Offline = no revocation list and no clock-tamper protection.** A licence cannot be revoked before `not_after`; someone who controls the server clock
  or the product's code/trusted keys can defeat it. This is a commercial control, not DRM.
* A downgrade (renewal with lower limits) does not delete anything: over-limit environments/connections/users keep existing and are listed on the
  Licence page; only creating more, and running integrations that use an unlicensed connector, are blocked.
* Existing users outside the licensed domain keep working; the domain rule applies to creating users. The bootstrap admin is created by CLI and is not checked.
* Licences are per organisation. Features like Fusion/Agent are covered only through the `connectors` list (`fusion`, `remote`-bound connections count as their real type).

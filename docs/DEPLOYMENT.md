# Deployment

Files: `backend/Dockerfile`, `frontend/Dockerfile` (+ `frontend/deploy/` nginx config), `docker-compose.yml`, `.env.example`, `deploy/k8s/` (Kustomize), `.github/workflows/ci.yml`,
`scripts/smoke.py`, `scripts/compose_smoke.sh`, `scripts/make_lock.py`, `scripts/security_scan.py`.

> **Read "What was and was not verified" at the end first.** Docker, Kubernetes, PostgreSQL and a CI runner were not available where this was written, so **no image was built,
> no container started and no manifest applied**. Each command inside the files was run locally where it could be, and the stack's behaviour was tested by starting the same
> processes by hand; the pieces that need Docker are checked by CI jobs that have never run. Expect to fix small things on first contact.

## Architecture

```
 browser ──https──> TLS terminator / ingress  (must pass the Host header, set X-Forwarded-Proto)
                         │
                       web (nginx, :8080)   static single-page app + CSP/security headers; proxies /api/, /healthz, /readyz
                         │  (Host preserved)
                       api (uvicorn, N processes, :8000)  ── not reachable from outside
                         │
        ┌────────────────┼──────────────────┬──────────────────────────┐
     PostgreSQL        Redis (queue)    artifact store (uploads, spooled chunks, run artifacts)
        ▲                 ▲                        ▲  shared by api and workers: a volume (one host) or S3-compatible storage
        │                 │                        │
   worker ×N (python -m udi.worker)   scheduler ×1 (udi.scheduler)   notifier ×1 (udi.notifier)
```

One backend image runs four roles (the command chooses). Secure Agents run **in customers' networks**, outside this stack: see `SECURE_AGENT.md`.

## Option A: Docker Compose (one host)

```bash
cp .env.example .env     # then edit: POSTGRES_PASSWORD, UDI_JWT_SECRET, UDI_SECRETS_KEY, UDI_ADMIN_EMAIL, UDI_ADMIN_PASSWORD, UDI_PUBLIC_URL
docker compose up -d --build
open http://localhost:8080          # sign in with UDI_ADMIN_EMAIL / UDI_ADMIN_PASSWORD
# afterwards: delete UDI_ADMIN_PASSWORD from .env (it is only used while the administrator does not exist)
python scripts/smoke.py --base http://localhost:8080 --email you@example.com --password '...' --expect-web   # optional end-to-end check
```

What starts: `postgres`, `redis`, a one-shot `migrate` (schema + roles/permissions + the first administrator, idempotent), then `api`, `worker` (2 replicas: `--scale worker=4`),
`scheduler`, `notifier` and `web` (the only published port, `WEB_PORT`, default 8080). Put your own TLS terminator in front of `web` for anything but evaluation.
The compose file refuses to start with a missing secret. `scripts/compose_smoke.sh` does the whole thing with throw-away secrets and tears it down (used by CI).

* **Several hosts:** compose shares the `artifacts` volume between api and workers, which only works on one host. Use S3-compatible storage (`UDI_ARTIFACT_BACKEND=s3`, `OBJECT_STORE.md`).
* Postgres and Redis are included for convenience. Production should use managed or properly operated instances (backups, upgrades, monitoring); change `UDI_DATABASE_URL` / `UDI_REDIS_URL`.

## Option B: Kubernetes (Kustomize)

```bash
docker build -t REGISTRY/udi-backend:1.0.0 backend && docker build -t REGISTRY/udi-web:1.0.0 frontend && docker push ...        # both
# 1. edit deploy/k8s/configmap.yaml (UDI_PUBLIC_URL, bucket, region) and deploy/k8s/ingress.yaml (host, class, TLS issuer)
kubectl apply -f deploy/k8s/namespace.yaml
kubectl -n udi create secret generic udi-secrets --from-literal=UDI_DATABASE_URL=... --from-literal=UDI_REDIS_URL=... \
   --from-literal=UDI_JWT_SECRET=... --from-literal=UDI_SECRETS_KEY=...        # see deploy/k8s/secret.example.yaml (UDI_SECRETS_KEY: BACK IT UP)
kubectl -n udi create secret generic udi-bootstrap --from-literal=UDI_ORG_CODE=acme --from-literal=UDI_ORG_NAME=Acme \
   --from-literal=UDI_ADMIN_EMAIL=you@example.com --from-literal=UDI_ADMIN_PASSWORD='a long passphrase without your name'   # first install only
(cd deploy/k8s && kustomize edit set image udi-backend=REGISTRY/udi-backend:1.0.0 udi-web=REGISTRY/udi-web:1.0.0)
# job-migrate.yaml references the image too: set it to the same tag
kubectl apply -f deploy/k8s/job-migrate.yaml && kubectl -n udi wait --for=condition=complete job/udi-migrate --timeout=300s
kubectl apply -k deploy/k8s
kubectl -n udi delete secret udi-bootstrap          # the one-time administrator password is no longer needed
```

Included: api (2 replicas, readiness `/readyz`, liveness `/healthz`, startup probe, rolling update with no unavailable pods), worker (2, 90 s grace to checkpoint), scheduler and notifier
(1 each), web (2), services, ingress (TLS, large-body and unbuffered-upload annotations), HPAs for api and worker, PodDisruptionBudgets, a NetworkPolicy so only `web` reaches the API, and
restricted-profile security contexts (non-root, no privilege escalation, all capabilities dropped, seccomp default). **Not included:** PostgreSQL, Redis and the object store (use managed
services), egress NetworkPolicies (workers must reach customer systems: write yours), metrics/alerting, Secrets management (use your vault / External Secrets / sealed secrets), a service mesh.

**Object storage is required with more than one pod** (api and workers must see the same uploads and spooled chunks); the configmap defaults to S3. A ReadWriteMany volume at `UDI_ARTIFACT_DIR` also works.

## Configuration reference

Required: `UDI_DATABASE_URL` (`postgresql+psycopg://user:pass@host:5432/udi`), `UDI_JWT_SECRET` (32+ random characters), `UDI_SECRETS_KEY` (Fernet key).
Strongly recommended: `UDI_REDIS_URL` (without it the SQL queue is used: single-node ceiling, ~130-200 claims/s on SQLite), `UDI_PUBLIC_URL` (https), `UDI_ARTIFACT_BACKEND=s3` + `UDI_S3_*`.

| Variable | Default | Meaning |
|---|---|---|
| `UDI_TRUST_PROXY` | 0 | `1` behind the web tier/ingress: the Origin check compares against `X-Forwarded-Host`. Also needs the proxy to send it. |
| `FORWARDED_ALLOW_IPS` | 127.0.0.1 | uvicorn trusts `X-Forwarded-For` only from these addresses; set to your proxy (the example files use `*` because the API is unreachable except from `web`). Affects the recorded sign-in address and rate limiting. |
| `UDI_HSTS` | 0 | `1` once the site is https-only (the nginx tier also sends HSTS when `X-Forwarded-Proto` is https). |
| `UDI_ALLOWED_ORIGINS` | - | extra browser origins allowed to make state-changing calls (comma-separated) |
| `UDI_API_PROCESSES` | 2 | uvicorn processes per API container (about one core each; one process does not scale across clients, see `PERFORMANCE.md`) |
| `UDI_DB_POOL_SIZE` / `_MAX_OVERFLOW` / `_POOL_TIMEOUT` | 5 / 10 / 30 | per pool; **see "Database connections"** |
| `UDI_DASHBOARD_CACHE_SECONDS` | 5 | dashboard run statistics may be this old; 0 = exact |
| `UDI_LOGIN_ATTEMPTS_PER_MINUTE`, `UDI_LOCKOUT_THRESHOLD`, `UDI_LOCKOUT_MINUTES` | 5, 5, 15 | sign-in protections (`SECURITY.md`); the per-minute limiter is per process |
| `UDI_LICENCE_ENFORCEMENT`, `UDI_LICENCE_PUBLIC_KEYS` | on, - | licensing (`LICENSING.md`) |
| `UDI_AGENT_SIGNING_KEY` | - | needed for Secure Agents |
| `UDI_UPLOAD_MAX_MB`, `UDI_UPLOAD_RETENTION_DAYS`, `UDI_SCAN_BACKEND`, `UDI_SCAN_REQUIRED`, `UDI_CLAMD_*` | 200, 90, none, 0 | uploads (`FILES.md`); keep the proxy body limit (`UPLOAD_MAX_BODY`, ingress `proxy-body-size`) above `UDI_UPLOAD_MAX_MB` |
| `UDI_DATABASE_FILE_DIRS` | - | directories in which database connections may open SQLite/Access files (comma or ; separated); empty = file databases refused |
| `UDI_ARTIFACT_DIR` / `UDI_ARTIFACT_BACKEND=s3`, `UDI_S3_*` | local dir / local | artifact store (`OBJECT_STORE.md`) |
| `UDI_SCHEDULER_TICK_SECONDS`, `UDI_NOTIFIER_TICK_SECONDS`, `UDI_LEASE_SECONDS`, `UDI_POLL_SECONDS`, `UDI_MAX_ATTEMPTS`, `UDI_LOG_LEVEL` | 5, 5, 60, 1, 5, INFO | background processes |
| `UDI_ALLOW_PRIVATE_DESTINATIONS`, `UDI_ALLOW_*_CONNECTORS`, `UDI_CONNECTOR_ALLOWED_HOSTS` | off | **development only**: they weaken the outbound (SSRF) protection. Never set in production unless you understand the consequence. |

Never put secrets in the ConfigMap, the compose file or the image; the example files read them from `.env` / a Secret.

## Database connections (read before scaling)

Every API **process** holds three connection pools (platform, execution store, and the secrets/queue pool), each up to `POOL_SIZE + MAX_OVERFLOW` connections; each worker process holds one.
Worst case = `pods x UDI_API_PROCESSES x 3 x (size + overflow)` for the API, plus workers. The Kubernetes defaults (10 + 5, 2 processes, up to 8 pods) can reach ~720 connections: **more than
PostgreSQL's default `max_connections` of 100.** Either lower the pool sizes (typical load uses only a few connections per process), raise `max_connections`, or add a pooler. A pooler
(PgBouncer) was **not tested** with this application; transaction-pooling mode needs care with prepared statements. Pool exhaustion shows as `QueuePool limit ... reached` in the API log.

## TLS, proxies and cross-site protection

* Terminate TLS at the ingress/load balancer; set `UDI_PUBLIC_URL` to the https address and (once https-only) `UDI_HSTS=1`. Single sign-on needs `UDI_PUBLIC_URL` to be the address the **browser** uses.
* The proxy chain must pass the browser's **Host** header unchanged (nginx: `proxy_set_header Host $http_host`, already in `frontend/deploy/default.conf.template`; Kubernetes ingress: the default).
  A proxy that rewrites Host makes every state-changing browser request fail with `CSRF_ORIGIN` (found the hard way with the Vite dev proxy). It must also set `X-Forwarded-Proto`.
* The bundled nginx sets a strict **Content-Security-Policy** for the static app (`default-src 'self'`, scripts from self only, no framing). It was verified in real Chrome against the production build:
  zero violations on all 16 pages including the flow designer, and an injected inline script is blocked (`frontend/e2e/csp_orchestrator.py`). If you terminate at a CDN that rewrites HTML or injects scripts, re-check.

## Operations

* **First install / every upgrade:** run the migration step first (compose: automatic, runs again on `up`; Kubernetes: `job-migrate.yaml`). It does `alembic upgrade head`, grants any newly added permissions to the
  built-in roles (`--seed-only`; skipping this leaves new permissions such as `sso.manage` ungranted), and creates the administrator only if missing. Then roll out the new image.
* **Rolling upgrades are not guaranteed zero-downtime:** migrations are applied before the new pods start while old pods are still serving, and are not designed to be compatible with the previous version.
  For a risky release stop the API (scale to 0), migrate, deploy. Downgrades exist (`alembic downgrade`, tested up/down/up on SQLite) but can drop data: restore from backup instead.
* **Back up:** the database (managed PITR or `pg_dump`); the **artifact store** (S3 versioning, or the volume); and **`UDI_SECRETS_KEY` somewhere other than the cluster**, because without it every stored connection credential is unrecoverable. Redis holds the job queue (AOF enabled in compose): a lost queue means queued, not-yet-started runs must be started again; recovery from Redis loss was not tested.
* **Health:** `GET /healthz` (process up; never touches the database), `GET /readyz` (database answers; 503 otherwise). Logs go to stdout. There is **no metrics endpoint yet** (Prometheus): watch queue depth and worker liveness on the Dashboard/Workers pages and alert on agent-offline, failed-run and notification failures there.
* **Capacity:** start with `UDI_API_PROCESSES` = cores per API pod, 2+ API pods, workers sized to what your source/target systems tolerate, chunk sizes in the thousands (`PERFORMANCE.md`).
* **Secure Agents:** run one per customer network with outbound HTTPS to the control plane only (`python -m udi.agent`, the same image works); see `SECURE_AGENT.md`.
* **Dependencies:** images install the versions pinned in `backend/requirements.lock` (the versions the tests ran on); refresh with `python scripts/make_lock.py` after a green run, and run `python scripts/security_scan.py` before every release (the result is a point-in-time snapshot).

## What was and was not verified

Verified here (2026-12-19, Windows, SQLite, Chrome):
* A fresh virtual environment with only `requirements.txt` + `requirements.lock` installs and imports every entrypoint (API, worker, scheduler, notifier, EBS, SSO, the PostgreSQL driver).
* The exact commands the containers run: `alembic upgrade head` / `downgrade base` / `upgrade head` / `check` (clean), `udi.platform.bootstrap` (`--seed-only`, first run, rerun without the password), the Dockerfile's API command (2 processes, proxy headers honoured from a trusted proxy, no `Server` banner), `udi.worker`, `udi.scheduler`, `udi.notifier`.
* `scripts/smoke.py` against a hand-started API + worker sharing one artifact directory: readiness, sign-in, refusal of a wrong password and a foreign Origin, file upload, a flow run to SUCCEEDED through the queue and a worker, sign-out. All 16 checks pass.
* The nginx tier's static-app behaviour, **re-implemented in a small Python server with the same CSP/headers read from `security-headers.conf`**, driven by real Chrome through all 16 pages plus the designer: 0 CSP violations, enforcement proven.
* All YAML files parse; `/readyz` and the `--seed-only` mode have tests; the full backend suite and the browser scripts pass.

**Not verified: treat as untested.** Building either image; running the Compose stack; the nginx configuration itself (never loaded by nginx: template substitution, `map`/`add_header` behaviour, proxying);
the Kubernetes manifests (never applied or schema-validated: the CI job uses kubeconform); the CI workflow (never run); **anything on PostgreSQL** (the application has only ever run on SQLite; migrations were
hand-written and verified on SQLite; JSON columns have PostgreSQL variants that were never exercised) or **Redis**; Python 3.12/3.14 and Node versions other than the ones used here (3.15, Node 26); Linux (all runs were on Windows);
S3 against real AWS; PgBouncer; multi-node behaviour of anything. The CI jobs `postgres` and `compose-smoke` are designed to be the first real signal; run them before trusting any of this.

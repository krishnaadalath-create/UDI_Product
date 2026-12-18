# Execution Engine

## Control plane vs data plane
API (control plane) validates, persists a **QUEUED run bound to the exact published version**, enqueues a job and
returns `202`. Workers (`python -m udi.worker`, data plane) claim jobs, resolve environment connections + secrets,
and run the `Executor`. API and workers share only the database and the queue.

## Run / target lifecycle
Run: `QUEUED -> RUNNING -> SUCCEEDED | PARTIAL_SUCCESS | FAILED | PAUSED | CANCELLED`.
Target: `PENDING -> RUNNING -> SUCCEEDED | FAILED | SKIPPED | PAUSED | CANCELLED`. Targets are independent
pipelines: one failing never invalidates another; retry re-runs only unfinished targets from their checkpoints.

## Queue contract (`udi/jobs.py`)
Leases + heartbeats, at-least-once delivery. `claim` counts an attempt; a dead worker's lease expires and the job is
re-claimed (no reaper). `ack/nack/heartbeat` are rejected from a worker that lost its lease. Backends: `MemoryQueue`,
`RedisQueue` (one ZSET, WATCH/MULTI claim, no Lua; FIFO via sequence-prefixed ids), `SqlQueue` (Redis-free).
Selected by `UDI_REDIS_URL`. A single contract suite runs against all three.

## Reliability
* Checkpoint committed only after the target write is confirmed; `reconcile()` before every write; per-chunk
  idempotency key `run:target:seq` => redelivery/resume never duplicates writes.
* Overwrite targets truncate only on a run's first chunk (`first_chunk`), never on resume; `append` never truncates.
* Worker crash: lease lapses -> another worker resumes. Graceful SIGTERM: current chunk finishes + checkpoints, run
  returns to QUEUED, job is nack'ed. Poison job (> `UDI_MAX_ATTEMPTS` deliveries) fails its run. Unresolvable config
  fails the run without retry. One active run per flow+environment (409 `ALREADY_RUNNING`).
* Pause/cancel are cooperative, observed at chunk boundaries (a request is honoured after the current chunk).
  Cancelling keeps all committed work. Resume re-runs only PAUSED/PENDING targets; FAILED targets need explicit retry.

## Configuration (env)
`UDI_DATABASE_URL`, `UDI_JWT_SECRET`, `UDI_SECRETS_KEY` (Fernet), `UDI_REDIS_URL` (optional), `UDI_LEASE_SECONDS` (60),
`UDI_POLL_SECONDS` (1), `UDI_MAX_ATTEMPTS` (5), `UDI_INLINE_WORKER=1` (dev: run jobs inside the API process).

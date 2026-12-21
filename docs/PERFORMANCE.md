# Performance and load testing

Measured on **one Windows 11 machine (16 logical cores, 31 GB RAM, Python 3.15), SQLite on local disk, loopback network, client and server on the same machine**,
2026-12-19. These numbers show **scaling behaviour and bottlenecks**; they are not a capacity promise for PostgreSQL, other hardware, a real network or real connectors.
**Not measured:** PostgreSQL, Redis, S3, any real source/target system, more than one machine, runs longer than minutes, concurrent *executions* under the API load.

Tools (all in `perf/`, re-runnable): `bench_engine.py` (engine throughput + peak memory), `bench_queue.py` (queue), `bench_api.py` (real uvicorn server, seeded data, per-endpoint
latency percentiles at 1/16/64 clients), `bench_upload.py` (large upload/download with server memory tracking). Guards that keep the fixes from regressing:
`backend/tests/test_performance_guards.py`. Install `psutil` for the memory measurements.

## What the load test found and what was changed

| # | Finding (measured) | Cause | Change | After |
|---|---|---|---|---|
| 1 | **At 64 concurrent clients `/executions` returned HTTP 500 for every request (62 of 62) and stalled for 30-60 s; the dashboard did the same from 16 clients.** | **Connection-pool deadlock:** a request holds one pooled connection for its database session, then the execution store (and worker/queue reads, notifications, the agent sweep) took a *second* connection from the SAME pool. With enough concurrent requests each held one and waited for another until the 30 s pool timeout. Raising the pool only moves the threshold. | The execution store and the side reads now use their **own pool** (`store_engine`); pool size/overflow/timeout are configurable (`UDI_DB_POOL_SIZE`, `UDI_DB_MAX_OVERFLOW`, `UDI_DB_POOL_TIMEOUT`). | 0 errors at 64 clients on every endpoint. A test with a 2-connection pool proves the deadlock is gone (and fails if the fix is removed). |
| 2 | `GET /flows` with 300 flows: **56 ms for ONE client, 304 SQL statements**; 8 req/s at 16 clients. | N+1: one query per flow, each loading the whole latest definition just to read two columns. | One query. | **5-7 ms, 4 statements** (8-10x). |
| 3 | `GET /executions` (20,000 runs): 26 ms single client, 55 statements for a 50-row page. | `select(runs)` dragged every run's `flow_json`; a permission query per row; "newest 50 of 20,000" sorted all of them (only `org_id` was indexed). | Narrow column list, one permission lookup, composite index `(org_id, started_at)` (migration 0017). | **4-5 ms, 6 statements** (5-6x). |
| 4 | `GET /dashboard`: 55-80 ms per call, throughput *fell* under concurrency (13 req/s single, 3-5 req/s at 16 clients). | Up to 5,000 runs loaded and aggregated in Python per request (CPU-bound; threads share one interpreter lock); plus an `UPDATE` + commit (expire stale approvals) on every read. | Reads write only when something must expire; the run statistics are cached for `UDI_DASHBOARD_CACHE_SECONDS` (default **5** from the production entrypoint, 0 = exact, for direct construction/tests) with single-flight recomputation. | **7-8 ms, 111-131 req/s single client** (10x); numbers up to 5 s old by design (the response's `until` says which instant). |

Everything else behaved as expected. Not changed on purpose: the CSV connector's per-chunk cost (see below).

## API (single uvicorn process vs 4 processes; 20,000 runs and 300 flows seeded; 5 s per cell)

Throughput in req/s, p95 latency in ms; **0 errors in every cell** except one noted below.

| Endpoint | clients | 1 process req/s | p95 | 4 processes req/s | p95 |
|---|---|---|---|---|---|
| `GET /healthz` (no auth/DB) | 1 / 16 / 64 | 854 / 821 / 821 | 1.6 / 22.9 / 93.6 | 877 / 1026 / see note | 1.5 / 32 / - |
| `GET /me` (auth + permission lookup) | 1 / 16 / 64 | 262 / 219 / 225 | 4.5 / 94.8 / 428.8 | 370 / 944 / 858 | 3.6 / 26.3 / 94.2 |
| `GET /flows` (300) | 1 / 16 / 64 | 144 / 57 / 75 | 7.6 / 359.8 / 1041 | 185 / 456 / 297 | 6.1 / 52.4 / 294 |
| `GET /executions` (20,000 runs) | 1 / 16 / 64 | 205 / 126 / 144 | 5.7 / 156.7 / 636.6 | 238 / 576 / 381 | 5.0 / 37.5 / 219 |
| `GET /dashboard` (24 h, cached 5 s) | 1 / 16 / 64 | 111 / 59 / 62 | 10.5 / 332 / 1718 | 117 / 143 / 91 | 9.6 / 217 / 959 |
| `POST /auth/login` (scrypt) | 1 / 16 | 29 / 122 | 36.9 / 339 | 20 / 81 | 58.6 / 266 |

Reading it:

* **One Python process does not scale across clients:** throughput at 16 clients is *no better than at 1* (the endpoints run in a thread pool but share one interpreter lock). **Scale API throughput with processes** (`uvicorn --workers N` or several containers): 4 processes gave 3-4x at 16 clients (`/me` 219 -> 944, `/flows` 57 -> 456, `/executions` 126 -> 576). All state is in the database, so processes need no coordination.
* Latency grows with queued clients, as expected for a saturated server; at 64 clients on one process `/flows` p95 is ~1 s. Size the number of processes to the peak concurrent users, not the average.
* The dashboard under many concurrent *different* windows still costs ~55 ms of CPU per miss; with the default 5 s cache concurrent identical requests share one computation.
* **Login costs about 33 ms of CPU each by design (scrypt)**; it saturates at ~120-140 logins/s on one process, and the per-account lockout and the rate limiter (`UDI_LOGIN_ATTEMPTS_PER_MINUTE`) are what bound a guessing attack. The rate limiter's counters are per process.
* One anomaly, **seen once and not reproduced in two reruns:** `/healthz` at 64 clients against 4 processes logged 16 read timeouts in the first cell right after start-up (probably 64 simultaneous new connections against a fresh listener). Unexplained; noted, not claimed fixed.
* The login phase leaves ~500-1000 live sessions (one per login). The load test showed nothing ever deleted expired or revoked session rows, so the table grew by one row per sign-in forever; the scheduler now removes sessions that expired or were revoked more than 7 days ago (checked at most every 10 minutes; live and recent ones are kept) together with finished single-sign-on transients.

## Engine (CSV file -> map -> target; local files and SQLite; 16 cores but the engine is single-threaded per run)

| Rows (file) | Flow | chunk | rows/s | time | **peak memory** |
|---|---|---|---|---|---|
| 1,000,000 (98 MB) | CSV -> map -> CSV | 5,000 | 60,000-66,000 | 15-17 s | **73-75 MB** |
| 1,000,000 | CSV -> CSV (no map) | 5,000 | 77,000-82,000 | 12-13 s | 73 MB |
| 1,000,000 | CSV -> map -> **SQLite table** | 5,000 | **90,000** | 11 s | 78 MB |
| 1,000,000 | CSV -> map -> CSV | **500** | 12,000-22,000 | 45-84 s | 73 MB |
| 100,000 | CSV -> map -> database | 5,000 | 104,000 | 1.0 s | 74 MB |

* **Memory is flat:** 75 MB for a 98 MB, 1,000,000-row file; going from 100,000 to 1,000,000 rows changes it by about 2 MB. Runs are streamed and chunked.
* **Chunk size matters for file targets.** The CSV connector fsyncs its idempotency ledger twice and the data once per chunk (so a crash can never apply a chunk twice or lose a recorded one), about 40 ms per chunk on this disk and constant (no growth with run length). With 500-row chunks a million rows is 2,000 chunks; with 5,000, 200. **Use chunk sizes of several thousand for file targets**; the durability cost was deliberately not removed. Timings on a different disk (or network storage) will differ markedly.
* Map expressions cost ~15-20 % (66k vs 82k rows/s here). Database targets batch through the connector, so are not slower than files at the same chunk size on SQLite.

## Queue and workers

| Queue (3,000 jobs) | workers | claim+ack per second | duplicates / lost |
|---|---|---|---|
| In-memory | 1 / 4 / 8 | 9,000 / 9,400 / 9,000 | 0 / 0 |
| SQL on SQLite file | 1 / 4 / 8 | 209 / 134 / 133 | **0 / 0** |

Every job was delivered **exactly once** with 8 competing workers. The SQL queue is limited by SQLite's single writer (and enqueue ~430-480/s, one transaction per job); extra workers do not add queue throughput, they add *execution* parallelism, which is what a job is (an execution runs seconds to hours), so ~130 claims/s is far more than needed. **Redis (and PostgreSQL) were not measured.**

## Large files through the API

| Size | Upload | Download | Server peak memory above idle (118 MB) | Integrity |
|---|---|---|---|---|
| 50 MB | 1.3 s (39 MB/s) | 0.3 s (168 MB/s) | +9 MB | identical SHA-256 |
| 250 MB | 2.5 s (107 MB/s) | 1.6 s (172 MB/s) | **+7 to +9 MB** | identical SHA-256 |

The server never holds the file in memory (streamed in and out), including detection, validation and the integrity hash. Local-disk artifact store; an S3 store was only tested for correctness, not speed.

## Capacity guidance (derived from the above, for this kind of hardware; verify on yours)

* API: start with `workers = number of cores` processes behind one proxy, a database pool of `UDI_DB_POOL_SIZE` ~10-20 per process (two pools per process: platform and execution store), and raise it only when you see pool timeouts in the log.
* Executions: bounded by worker processes (`python -m udi.worker`, one execution per worker at a time) and by the downstream systems, not by the engine (60-90k rows/s per run on local files).
* Use chunk sizes in the thousands; use the dashboard cache default; keep `limit` on list calls.

## Not done / known limits of this testing

* No PostgreSQL, Redis, S3, real network, multi-machine or soak/endurance test (hours/days); no memory-leak test over long runs.
* Executions were not run *during* the API load, so contention between workers and the API on one database is unmeasured.
* No browser/UI rendering performance measurement (large flow canvases, 10,000-row tables).
* The load generator (Python threads) shares the machine with the server; numbers above ~1,000 req/s are partly client-limited.
* The percentile figures come from 5-second cells (a few hundred to a few thousand requests); treat differences under ~20 % as noise. Earlier runs on the same code varied by that much.

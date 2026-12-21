"""Job queue benchmark: enqueue rate, then claim+ack with 1/4/8 concurrent workers (threads), checking every job is delivered EXACTLY once.
Uses the SQL queue on a file SQLite database (the Redis-free deployment). SQLite serialises writers, so this measures the single-node ceiling, not PostgreSQL/Redis.
Usage: python perf/bench_queue.py <scratch-dir> [jobs]"""
import sys, threading, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
import sqlalchemy as sa
from udi.jobs import SqlQueue, MemoryQueue, jobs_md

work = Path(sys.argv[1]); work.mkdir(parents=True, exist_ok=True)
N = int(sys.argv[2]) if len(sys.argv) > 2 else 5000


def drain(q, workers):
    seen, lock, errs = {}, threading.Lock(), []
    def run(w):
        while True:
            try:
                j = q.claim(f"w{w}", 60)
            except Exception as e:  # noqa: BLE001
                errs.append(repr(e)[:120]); return
            if j is None:
                return
            with lock: seen[j.id] = seen.get(j.id, 0) + 1
            q.ack(j.id, f"w{w}")
    ts = [threading.Thread(target=run, args=(i,)) for i in range(workers)]
    t0 = time.perf_counter(); [t.start() for t in ts]; [t.join() for t in ts]
    return time.perf_counter() - t0, seen, errs


for label, make in (("memory", lambda i: MemoryQueue()), ("SQL (SQLite file)", None)):
    print(f"\n== {label}, {N:,} jobs")
    for workers in (1, 4, 8):
        if make:
            q = make(workers)
        else:
            f = work / f"q{workers}.db"; f.unlink(missing_ok=True)
            e = sa.create_engine(f"sqlite:///{f.as_posix()}", connect_args={"timeout": 30}); jobs_md.create_all(e); q = SqlQueue(e)
        t0 = time.perf_counter()
        for i in range(N): q.enqueue({"i": i})
        te = time.perf_counter() - t0
        dt, seen, errs = drain(q, workers)
        dup = sum(1 for v in seen.values() if v > 1)
        print(f"  {workers} worker(s): enqueue {N / te:8,.0f}/s | claim+ack {len(seen) / dt:8,.0f}/s | delivered {len(seen):,}/{N:,} duplicates {dup} errors {len(errs)} {errs[:1]}")

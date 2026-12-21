"""Engine throughput and memory benchmark (no HTTP). Measures rows/second and PEAK process memory for flows of increasing size, to show whether memory stays flat
(streaming, chunked) or grows with the data. Everything is local files / SQLite, so numbers are about the engine, not about any real database or network.
Usage: python perf/bench_engine.py <scratch-dir> [rows ...]      e.g.  python perf/bench_engine.py C:/tmp/perf 50000 200000 1000000"""
import csv, os, sys, threading, time
from pathlib import Path
import psutil
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from udi.artifacts import LocalArtifactStore, set_store_for_tests
from udi.connectors.csv_connector import CsvConnector
from udi.connectors.db_connector import DatabaseConnector
from udi.engine.executor import Executor
from udi.engine.graph import Flow
from udi.engine.store import Store
from udi.sdk import ConnectionConfig, ConnectorRegistry

work = Path(sys.argv[1]); work.mkdir(parents=True, exist_ok=True)
SIZES = [int(x) for x in sys.argv[2:]] or [50_000, 200_000]
proc = psutil.Process()
set_store_for_tests(LocalArtifactStore(work / "artifacts"))


class Peak:
    """Samples resident memory every 20 ms in a thread and keeps the maximum."""
    def __enter__(self):
        self.max, self.stop = proc.memory_info().rss, False
        def run():
            while not self.stop:
                self.max = max(self.max, proc.memory_info().rss); time.sleep(0.02)
        self.t = threading.Thread(target=run, daemon=True); self.t.start(); return self
    def __exit__(self, *a):
        self.stop = True; self.t.join()


def make_csv(path, n):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["id", "name", "email", "amount", "created", "note"])
        for i in range(n):
            w.writerow([i, f"Customer {i}", f"c{i}@example.com", f"{i % 1000}.{i % 100:02d}", "2026-01-31", "x" * 40])


def run(label, flow, reg):
    base = proc.memory_info().rss
    with Peak() as pk:
        t0 = time.perf_counter(); ex = Executor(reg, Store()); rid = ex.prepare(flow); res = ex.execute(rid); dt = time.perf_counter() - t0
    n = res.targets["t"]["records_written"]
    print(f"  {label:<34} {res.status:<10} {n:>9,} rows  {dt:7.1f}s  {n / dt:>9,.0f} rows/s  peak RSS {pk.max / 2**20:6.0f} MB (+{(pk.max - base) / 2**20:.0f})")
    return res.status == "SUCCEEDED"


def csv_flow(chunk, with_map=True, validate=False):
    nodes = [{"id": "s", "type": "source", "config": {"connection": "files", "object": "in.csv"}}]
    prev = "s"; edges = []
    if with_map:
        nodes.append({"id": "m", "type": "map", "config": {"mappings": [{"target": "id", "source": "id"}, {"target": "name", "expr": "upper(name)"}, {"target": "email", "source": "email"},
                                                                          {"target": "amount", "expr": "float(amount) * 1.2"}, {"target": "created", "source": "created"}]}})
        edges.append({"source": prev, "target": "m"}); prev = "m"
    nodes.append({"id": "t", "type": "target", "config": {"connection": "out", "object": "out.csv"}})
    edges.append({"source": prev, "target": "t"})
    return Flow(code="perf", chunk_size=chunk, nodes=nodes, edges=edges)


ok = True
print(f"CPU cores: {os.cpu_count()}, RAM: {psutil.virtual_memory().total / 2**30:.0f} GB, Python {sys.version.split()[0]}")
for n in SIZES:
    print(f"\n== {n:,} rows")
    src = work / "in.csv"; make_csv(src, n); print(f"  input file: {src.stat().st_size / 2**20:.0f} MB")
    reg = ConnectorRegistry(); reg.register_type("csv", CsvConnector); reg.register_type("database", DatabaseConnector)
    reg.register_connection("files", ConnectionConfig(connector_type="csv", settings={"base_dir": str(work)}))
    reg.register_connection("out", ConnectionConfig(connector_type="csv", settings={"base_dir": str(work)}))
    for chunk in (500, 5000):
        (work / "out.csv").unlink(missing_ok=True)
        ok &= run(f"csv -> map -> csv, chunk {chunk}", csv_flow(chunk), reg)
    (work / "out.csv").unlink(missing_ok=True)
    ok &= run("csv -> csv (no map), chunk 5000", csv_flow(5000, with_map=False), reg)
    # file -> SQLite database (real inserts and a per-chunk idempotency ledger)
    db = work / f"t{n}.db"; db.unlink(missing_ok=True)
    import sqlalchemy as sa
    e = sa.create_engine(f"sqlite:///{db.as_posix()}")
    with e.begin() as c: c.execute(sa.text("create table customers (id integer primary key, name text, email text, amount real, created text)"))
    reg.register_connection("dbo", ConnectionConfig(connector_type="database", settings={"url": f"sqlite:///{db.as_posix()}"}))
    f = csv_flow(5000); f.nodes[-1].config.update({"connection": "dbo", "object": "customers"})
    ok &= run("csv -> map -> database (SQLite)", f, reg)
    with e.connect() as c: print("  rows in the database:", c.execute(sa.text("select count(*) from customers")).scalar())
    e.dispose()
print("\nDONE", "(all runs succeeded)" if ok else "(SOME RUN FAILED)")

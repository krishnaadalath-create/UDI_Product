"""Dashboard aggregation: pure functions over run rows (no I/O), so the numbers are unit-testable.

Definitions (also shown in the UI):
  * success rate  = SUCCEEDED / (SUCCEEDED + FAILED + PARTIAL_SUCCESS). Cancelled runs and runs still in flight are
    not outcomes, so they are excluded; with no finished outcome the rate is null, never 0% or 100%.
  * duration      = finished_at - started_at of SUCCEEDED runs only.
  * series bucket = hour when the window is <= 48h, otherwise day (UTC).
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta

OUTCOMES = ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS")
ACTIVE = ("QUEUED", "RUNNING", "PAUSED")


def _bucket(dt: datetime, hourly: bool) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0) if hourly else dt.replace(hour=0, minute=0, second=0, microsecond=0)


def success_rate(counts: dict) -> float | None:
    done = sum(counts.get(s, 0) for s in OUTCOMES)
    return None if done == 0 else round(counts.get("SUCCEEDED", 0) / done, 4)


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, max(0, math.ceil(p * len(v)) - 1))]  # nearest-rank


def summarise(rows: list[dict], *, since: datetime, until: datetime, top: int = 5, recent_failures: int = 8) -> dict:
    counts = Counter(r["status"] for r in rows)
    hourly = (until - since) <= timedelta(hours=48)
    step = timedelta(hours=1) if hourly else timedelta(days=1)
    series: dict[datetime, Counter] = defaultdict(Counter)
    b = _bucket(since, hourly)
    while b <= until:  # every bucket present, so empty periods are visible as zero rather than missing
        series[b]
        b += step
    for r in rows:
        series[_bucket(r["started_at"], hourly)][r["status"]] += 1

    secs = [(r["finished_at"] - r["started_at"]).total_seconds() for r in rows
            if r["status"] == "SUCCEEDED" and r["finished_at"] and r["started_at"]]

    per_flow: dict[tuple, dict] = {}
    for r in rows:
        if r["status"] not in ("FAILED", "PARTIAL_SUCCESS"):
            continue
        k = (r["flow_code"], r["environment_code"])
        e = per_flow.setdefault(k, {"flow": r["flow_code"], "environment": r["environment_code"], "failures": 0,
                                    "last_failure_at": None, "last_run_id": None})
        e["failures"] += 1
        if e["last_failure_at"] is None or r["started_at"] > e["last_failure_at"]:
            e["last_failure_at"], e["last_run_id"] = r["started_at"], r["id"]
    total_by_flow = Counter((r["flow_code"], r["environment_code"]) for r in rows)
    for k, e in per_flow.items():
        e["runs"] = total_by_flow[k]
    worst = sorted(per_flow.values(), key=lambda e: (-e["failures"], -e["last_failure_at"].timestamp()))[:top]

    fails = [{"id": r["id"], "flow": r["flow_code"], "version": r["flow_version"], "environment": r["environment_code"],
              "status": r["status"], "at": r["finished_at"] or r["started_at"], "error": (r["error"] or "")[:200]}
             for r in rows if r["status"] in ("FAILED", "PARTIAL_SUCCESS")][:recent_failures]  # rows are newest-first

    return {
        "total": len(rows),
        "by_status": dict(counts),
        "success_rate": success_rate(counts),
        "duration_seconds": {"avg": round(sum(secs) / len(secs), 2) if secs else None, "p95": percentile(secs, 0.95),
                             "samples": len(secs)},
        "bucket": "hour" if hourly else "day",
        "series": [{"start": k, "succeeded": c["SUCCEEDED"], "failed": c["FAILED"] + c["PARTIAL_SUCCESS"],
                    "other": sum(c.values()) - c["SUCCEEDED"] - c["FAILED"] - c["PARTIAL_SUCCESS"]}
                   for k, c in sorted(series.items())],
        "worst_flows": worst,
        "recent_failures": fails,
    }

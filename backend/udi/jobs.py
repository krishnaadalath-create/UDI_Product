"""Durable job queue with leases (at-least-once delivery) and worker registry.

Contract (identical for every backend, enforced by one shared test suite):
  * enqueue() persists a job.  claim() hands it to ONE worker for `lease_s` seconds and counts a delivery attempt.
  * heartbeat() extends the lease while the owner is alive.  If a worker dies, the lease expires and the job
    becomes claimable again - no separate reaper needed.  Executors resume from committed checkpoints, so
    redelivery never duplicates writes.
  * ack() removes the job; nack() releases it immediately for redelivery.  Both are no-ops unless the caller
    still owns the lease (a worker that lost its lease must not ack someone else's delivery).
Backends: MemoryQueue (tests / single process), RedisQueue (production), SqlQueue (Redis-free single-node)."""
from __future__ import annotations

import json
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable

from sqlalchemy import (Column, Engine, Float, Integer, MetaData, String, Table, Text, delete, func, insert, select,
                        update)

Clock = Callable[[], float]


@dataclass
class Job:
    id: str
    payload: dict
    attempts: int = 1  # deliveries so far, including this one


class JobQueue(ABC):
    @abstractmethod
    def enqueue(self, payload: dict) -> str: ...
    @abstractmethod
    def claim(self, worker_id: str, lease_s: float) -> Job | None: ...
    @abstractmethod
    def heartbeat(self, job_id: str, worker_id: str, lease_s: float) -> bool: ...
    @abstractmethod
    def ack(self, job_id: str, worker_id: str) -> bool: ...
    @abstractmethod
    def nack(self, job_id: str, worker_id: str) -> bool: ...
    @abstractmethod
    def stats(self) -> dict: ...


# --------------------------------------------------------------------------- memory
class MemoryQueue(JobQueue):
    def __init__(self, clock: Clock = time.time):
        self._clock, self._lock, self._seq = clock, threading.Lock(), 0
        self._jobs: dict[str, dict] = {}

    def enqueue(self, payload):
        with self._lock:
            self._seq += 1
            jid = uuid.uuid4().hex
            self._jobs[jid] = dict(payload=dict(payload), visible_at=0.0, owner=None, attempts=0, seq=self._seq)
            return jid

    def claim(self, worker_id, lease_s):
        with self._lock:
            now = self._clock()
            ready = sorted((j["seq"], k) for k, j in self._jobs.items() if j["visible_at"] <= now)
            if not ready:
                return None
            j = self._jobs[ready[0][1]]
            j.update(owner=worker_id, visible_at=now + lease_s, attempts=j["attempts"] + 1)
            return Job(ready[0][1], dict(j["payload"]), j["attempts"])

    def _owned(self, jid, worker_id):
        j = self._jobs.get(jid)
        return j if j and j["owner"] == worker_id and j["visible_at"] > self._clock() else None

    def heartbeat(self, job_id, worker_id, lease_s):
        with self._lock:
            j = self._owned(job_id, worker_id)
            if j:
                j["visible_at"] = self._clock() + lease_s
            return bool(j)

    def ack(self, job_id, worker_id):
        with self._lock:
            return self._jobs.pop(job_id, None) is not None if self._owned(job_id, worker_id) else False

    def nack(self, job_id, worker_id):
        with self._lock:
            j = self._owned(job_id, worker_id)
            if j:
                j.update(visible_at=0.0, owner=None)
            return bool(j)

    def stats(self):
        with self._lock:
            now = self._clock()
            ready = sum(1 for j in self._jobs.values() if j["visible_at"] <= now)
            return {"ready": ready, "in_flight": len(self._jobs) - ready}


# --------------------------------------------------------------------------- redis
class RedisQueue(JobQueue):
    """One ZSET `jobs`: member=job id, score=time it becomes claimable. Unclaimed => enqueue time (past);
    claimed => lease expiry (future). Claim is an optimistic WATCH/MULTI transaction (no Lua needed)."""

    def __init__(self, client, prefix: str = "udi", clock: Clock = time.time):
        self.r, self._clock = client, clock  # client must use decode_responses=True
        self.Z, self.PAY, self.OWN, self.ATT, self.SEQ = (f"{prefix}:jobs", f"{prefix}:payloads", f"{prefix}:owners",
                                                          f"{prefix}:attempts", f"{prefix}:seq")

    def enqueue(self, payload):
        # zero-padded sequence prefix: equal-score ZSET members sort lexicographically, so this keeps FIFO order
        jid = f"{self.r.incr(self.SEQ):014d}-{uuid.uuid4().hex[:8]}"
        pipe = self.r.pipeline()
        pipe.hset(self.PAY, jid, json.dumps(payload))
        pipe.zadd(self.Z, {jid: self._clock()})
        pipe.execute()
        return jid

    def claim(self, worker_id, lease_s):
        from redis.exceptions import WatchError
        with self.r.pipeline() as p:
            for _ in range(20):  # contention retries
                try:
                    p.watch(self.Z)
                    now = self._clock()
                    ids = p.zrangebyscore(self.Z, "-inf", now, start=0, num=1)
                    if not ids:
                        p.unwatch()
                        return None
                    jid = ids[0]
                    p.multi()
                    p.zadd(self.Z, {jid: now + lease_s}, xx=True)
                    p.hset(self.OWN, jid, worker_id)
                    p.hincrby(self.ATT, jid, 1)
                    _, _, attempts = p.execute()
                    raw = self.r.hget(self.PAY, jid)
                    return Job(jid, json.loads(raw), int(attempts)) if raw else None
                except WatchError:
                    continue
        return None

    def _owned(self, jid, worker_id) -> bool:
        score = self.r.zscore(self.Z, jid)
        return self.r.hget(self.OWN, jid) == worker_id and score is not None and score > self._clock()

    def heartbeat(self, job_id, worker_id, lease_s):
        if not self._owned(job_id, worker_id):
            return False
        self.r.zadd(self.Z, {job_id: self._clock() + lease_s}, xx=True)
        return True

    def ack(self, job_id, worker_id):
        if not self._owned(job_id, worker_id):
            return False
        pipe = self.r.pipeline()
        pipe.zrem(self.Z, job_id); pipe.hdel(self.PAY, job_id); pipe.hdel(self.OWN, job_id); pipe.hdel(self.ATT, job_id)
        pipe.execute()
        return True

    def nack(self, job_id, worker_id):
        if not self._owned(job_id, worker_id):
            return False
        pipe = self.r.pipeline()
        pipe.zadd(self.Z, {job_id: 0}, xx=True); pipe.hdel(self.OWN, job_id)
        pipe.execute()
        return True

    def stats(self):
        now = self._clock()
        ready = self.r.zcount(self.Z, "-inf", now)
        return {"ready": ready, "in_flight": self.r.zcard(self.Z) - ready}


# --------------------------------------------------------------------------- sql
jobs_md = MetaData()
queue_jobs = Table("queue_jobs", jobs_md,
                   Column("seq", Integer, primary_key=True, autoincrement=True), Column("id", String(40), unique=True),
                   Column("payload", Text), Column("visible_at", Float, index=True), Column("owner", String(100)),
                   Column("attempts", Integer, default=0))
workers = Table("workers", jobs_md,
                Column("id", String(100), primary_key=True), Column("host", String(200)), Column("pid", Integer),
                Column("started_at", Float), Column("last_seen", Float), Column("current_run", String(40)),
                Column("jobs_done", Integer, default=0))


class SqlQueue(JobQueue):
    """Same contract on the platform database. Claim is a conditional UPDATE (safe under concurrent workers on
    SQLite and PostgreSQL READ COMMITTED). For Redis-free single-node deployments and cross-process tests."""

    def __init__(self, engine: Engine, clock: Clock = time.time):
        self.e, self._clock = engine, clock

    def enqueue(self, payload):
        jid = uuid.uuid4().hex
        with self.e.begin() as c:
            c.execute(insert(queue_jobs).values(id=jid, payload=json.dumps(payload), visible_at=0.0, attempts=0))
        return jid

    def claim(self, worker_id, lease_s):
        now = self._clock()
        for _ in range(10):
            with self.e.begin() as c:
                row = c.execute(select(queue_jobs.c.id).where(queue_jobs.c.visible_at <= now)
                                .order_by(queue_jobs.c.seq).limit(1)).first()
                if not row:
                    return None
                n = c.execute(update(queue_jobs).where((queue_jobs.c.id == row[0]) & (queue_jobs.c.visible_at <= now))
                              .values(owner=worker_id, visible_at=now + lease_s, attempts=queue_jobs.c.attempts + 1)).rowcount
                if n == 1:
                    r = c.execute(select(queue_jobs.c.payload, queue_jobs.c.attempts)
                                  .where(queue_jobs.c.id == row[0])).one()
                    return Job(row[0], json.loads(r[0]), r[1])
        return None

    def _own(self, jid, worker_id):
        return (queue_jobs.c.id == jid) & (queue_jobs.c.owner == worker_id) & (queue_jobs.c.visible_at > self._clock())

    def heartbeat(self, job_id, worker_id, lease_s):
        with self.e.begin() as c:
            return c.execute(update(queue_jobs).where(self._own(job_id, worker_id))
                             .values(visible_at=self._clock() + lease_s)).rowcount == 1

    def ack(self, job_id, worker_id):
        with self.e.begin() as c:
            return c.execute(delete(queue_jobs).where(self._own(job_id, worker_id))).rowcount == 1

    def nack(self, job_id, worker_id):
        with self.e.begin() as c:
            return c.execute(update(queue_jobs).where(self._own(job_id, worker_id))
                             .values(visible_at=0.0, owner=None)).rowcount == 1

    def stats(self):
        now = self._clock()
        with self.e.begin() as c:
            ready = c.execute(select(func.count()).where(queue_jobs.c.visible_at <= now)).scalar() or 0
            total = c.execute(select(func.count()).select_from(queue_jobs)).scalar() or 0
        return {"ready": ready, "in_flight": total - ready}

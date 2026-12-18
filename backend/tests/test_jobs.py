"""One contract suite, three backends. RedisQueue is exercised on fakeredis (NOT a real Redis server)."""
import threading

import fakeredis
import pytest
from sqlalchemy import create_engine

from udi.jobs import MemoryQueue, RedisQueue, SqlQueue, jobs_md


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


@pytest.fixture(params=["memory", "redis", "sql"])
def q(request, tmp_path):
    clock = Clock()
    if request.param == "memory":
        queue = MemoryQueue(clock)
    elif request.param == "redis":
        queue = RedisQueue(fakeredis.FakeRedis(decode_responses=True), clock=clock)
    else:
        eng = create_engine(f"sqlite:///{(tmp_path / 'q.db').as_posix()}")
        jobs_md.create_all(eng)
        queue = SqlQueue(eng, clock)
    queue.clock = clock
    return queue


def test_fifo_and_exclusive_claim(q):
    a, b = q.enqueue({"n": 1}), q.enqueue({"n": 2})
    j1 = q.claim("w1", 30)
    j2 = q.claim("w2", 30)
    assert (j1.id, j1.payload["n"], j1.attempts) == (a, 1, 1) and j2.id == b
    assert q.claim("w3", 30) is None  # nothing left that is claimable
    assert q.stats() == {"ready": 0, "in_flight": 2}


def test_ack_removes_and_requires_ownership(q):
    jid = q.enqueue({})
    j = q.claim("w1", 30)
    assert q.ack(jid, "intruder") is False
    assert q.ack(j.id, "w1") is True
    assert q.stats() == {"ready": 0, "in_flight": 0}
    q.clock.t += 100
    assert q.claim("w2", 30) is None


def test_lease_expiry_redelivers_with_attempt_count(q):
    q.enqueue({"x": 1})
    first = q.claim("w1", 30)
    q.clock.t += 31  # w1 died: no heartbeat
    second = q.claim("w2", 30)
    assert second.id == first.id and second.attempts == 2 and second.payload == {"x": 1}
    # the dead worker lost the lease: it may not ack, heartbeat or nack
    assert q.heartbeat(first.id, "w1", 30) is False
    assert q.ack(first.id, "w1") is False and q.nack(first.id, "w1") is False
    assert q.ack(second.id, "w2") is True


def test_heartbeat_keeps_lease_alive(q):
    q.enqueue({})
    j = q.claim("w1", 30)
    for _ in range(5):
        q.clock.t += 20
        assert q.heartbeat(j.id, "w1", 30) is True
    assert q.claim("w2", 30) is None  # 100 s elapsed but never expired


def test_nack_releases_immediately(q):
    q.enqueue({})
    j = q.claim("w1", 30)
    assert q.nack(j.id, "w1") is True
    again = q.claim("w2", 30)
    assert again.id == j.id and again.attempts == 2


def test_concurrent_claims_never_double_deliver(q, tmp_path):
    n = 25
    for i in range(n):
        q.enqueue({"i": i})
    got, lock = [], threading.Lock()

    def worker(name):
        while True:
            j = q.claim(name, 60)
            if not j:
                return
            with lock:
                got.append(j.payload["i"])

    ts = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(got) == list(range(n))  # every job exactly once

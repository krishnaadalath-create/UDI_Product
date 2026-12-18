import datetime as dt
import decimal
import os
import time

import pytest

from udi.agent import protocol as P


def test_request_signature_binds_method_path_body_agent_time_and_nonce():
    priv, pub = P.generate_keypair()
    body = b'{"a":1}'
    h = P.sign_request(priv, "agent-1", "POST", "/api/v1/agent/poll", body, ts=1_000_000, nonce="n1")
    low = {k.lower(): v for k, v in h.items()}
    assert P.check_request_signature(pub, low, "POST", "/api/v1/agent/poll", body)
    for method, path, b in (("GET", "/api/v1/agent/poll", body), ("POST", "/api/v1/agent/result", body), ("POST", "/api/v1/agent/poll", b'{"a":2}'), ("POST", "/api/v1/agent/poll", b"")):
        assert not P.check_request_signature(pub, low, method, path, b), (method, path, b)
    for k, v in (("x-udi-agent", "agent-2"), ("x-udi-timestamp", "1000001"), ("x-udi-nonce", "n2")):
        assert not P.check_request_signature(pub, {**low, k: v}, "POST", "/api/v1/agent/poll", body), k
    assert not P.check_request_signature(P.generate_keypair()[1], low, "POST", "/api/v1/agent/poll", body)  # someone else's key
    assert not P.check_request_signature(pub, {k: v for k, v in low.items() if k != "x-udi-signature"}, "POST", "/api/v1/agent/poll", body)
    assert not P.check_request_signature(pub, {**low, "x-udi-signature": "not base64!!"}, "POST", "/api/v1/agent/poll", body)


def test_timestamp_window():
    now = time.time()
    assert P.timestamp_ok(str(int(now)), now) and P.timestamp_ok(str(int(now) - 100), now) and P.timestamp_ok(str(int(now) + 100), now)
    assert not P.timestamp_ok(str(int(now) - 500), now) and not P.timestamp_ok(str(int(now) + 500), now)
    assert not P.timestamp_ok("abc", now) and not P.timestamp_ok("", now) and not P.timestamp_ok(None, now)  # type: ignore[arg-type]


def test_nonces_are_unique_and_url_safe():
    priv, _ = P.generate_keypair()
    seen = {P.sign_request(priv, "a", "GET", "/", b"")["X-UDI-Nonce"] for _ in range(200)}
    assert len(seen) == 200 and all(len(n) >= 20 and all(c.isalnum() or c in "-_" for c in n) for n in seen)


def test_instructions_are_bound_to_content_and_tamper_evident():
    spriv, spub = P.generate_keypair()
    ins = {"id": "r1", "agent_id": "a1", "op": "read_batch", "exp": 2_000_000_000, "args": {"object": "x.csv", "n": 5}}
    sig = P.sign_instruction(spriv, ins)
    assert P.verify_instruction(spub, ins, sig)
    assert P.verify_instruction(spub, dict(reversed(list(ins.items()))), sig)  # key order is irrelevant (canonical JSON)
    for field, val in (("agent_id", "a2"), ("op", "write"), ("exp", 2_000_000_001), ("id", "r2")):
        assert not P.verify_instruction(spub, {**ins, field: val}, sig), field
    assert not P.verify_instruction(spub, {**ins, "args": {"object": "../../etc/passwd", "n": 5}}, sig)
    assert not P.verify_instruction(P.generate_keypair()[1], ins, sig)
    # a request signature is NOT a valid instruction signature and vice versa (domain separation)
    h = P.sign_request(spriv, "a1", "POST", "/x", P.canonical_json(ins), ts=1, nonce="n")
    assert not P.verify_instruction(spub, ins, h["X-UDI-Signature"])


def test_key_helpers_fingerprint_and_exclusive_private_key_file(tmp_path):
    priv, pub = P.generate_keypair()
    assert P.public_from_private(priv) == pub and P.fingerprint(pub).startswith("SHA256:") and P.fingerprint(pub) != P.fingerprint(P.generate_keypair()[1])
    f = str(tmp_path / "agent.key")
    P.write_private_key(f, priv)
    assert open(f).read() == priv
    with pytest.raises(FileExistsError):  # never silently replace an existing identity
        P.write_private_key(f, P.generate_keypair()[0])
    assert not P.verify("AAAA", "AAAA", b"x") and not P.verify(pub, "!!!", b"x")


def test_typed_record_round_trip_preserves_types_and_survives_json():
    import json
    rec = {"s": "x", "i": 3, "f": 1.5, "b": True, "n": None, "d": dt.date(2026, 12, 31), "t": dt.datetime(2026, 12, 31, 23, 59, 1),
           "dec": decimal.Decimal("10.50"), "raw": b"\x00\xffabc", "nested": {"d": dt.date(2020, 1, 2)}, "lst": [dt.date(2020, 1, 3), 1],
           "nan": float("nan"), "inf": float("inf")}
    wire = json.loads(json.dumps(P.encode_records([rec])))  # what actually crosses the network
    back = P.decode_records(wire)[0]
    assert back["d"] == dt.date(2026, 12, 31) and type(back["t"]) is dt.datetime and back["dec"] == decimal.Decimal("10.50") and back["raw"] == b"\x00\xffabc"
    assert back["nested"]["d"] == dt.date(2020, 1, 2) and back["lst"] == [dt.date(2020, 1, 3), 1] and back["n"] is None and back["b"] is True
    assert back["nan"] != back["nan"] and back["inf"] == float("inf")
    assert P.decode_records(P.encode_records([{"o": object.__class__}]))[0]["o"].startswith("<class")  # unknown types degrade to text, never crash
    assert P.decode_records([{"a": {"$date": "2026-01-01", "other": 1}}])[0]["a"] == {"$date": "2026-01-01", "other": 1}  # not a tag if it has siblings

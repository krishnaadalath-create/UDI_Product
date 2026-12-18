"""Secure Agent: enrolment, request authentication, rotation, revocation, permissions - against the real API over HTTP."""
import json
import time
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from agent_env import LiveApi
from udi.agent import protocol as P
from udi.agent.runtime import enroll
from udi.platform import models as m
from udi.sdk.egress import EgressPolicy, set_policy_for_tests


@pytest.fixture
def api(tmp_path):
    set_policy_for_tests(EgressPolicy())  # the control plane runs under PRODUCTION egress rules
    a = LiveApi(tmp_path)
    yield a
    a.close()
    set_policy_for_tests(None)


def signed_post(api, path, body: dict, priv, agent_id, **kw):
    raw = json.dumps(body, separators=(",", ":")).encode()
    h = {**P.sign_request(priv, agent_id, "POST", "/api/v1" + path, raw, **kw), "Content-Type": "application/json"}
    return api.http.post(path, content=raw, headers=h)


def raw_agent(api, tmp_path, name="a1"):
    """Enrol an agent without running its loops: returns (agent_id, private_key, cfg)."""
    d = tmp_path / name
    d.mkdir()
    cfg = enroll(api.base, api.new_token(name)["token"], name, str(d / "c.json"), str(d / "k"))
    return cfg["agent_id"], open(cfg["private_key_file"]).read().strip(), cfg


# ------------------------------------------------------------------ enrolment
def test_enrolment_is_single_use_hashed_at_rest_and_proves_key_possession(api, tmp_path):
    tok = api.new_token("alpha")
    assert tok["token"].startswith("udi_enr_") and "only once" in tok["note"] and tok["server_public_key"] == api.server_pub
    with Session(api.eng) as db, api.eng.connect() as c:  # the token is not stored: only its hash
        dump = json.dumps([tuple(r) for r in c.execute(text("select * from agent_enrollments"))], default=str)
    assert tok["token"] not in dump
    d = tmp_path / "x"; d.mkdir()
    cfg = enroll(api.base, tok["token"], "alpha", str(d / "c.json"), str(d / "k"))
    priv = open(cfg["private_key_file"]).read().strip()
    agent = api.get("/agents").json()["items"][0]
    assert agent["name"] == "alpha" and agent["status"] == "ACTIVE" and agent["fingerprint"] == P.fingerprint(P.public_from_private(priv))
    with api.eng.connect() as c:  # the server holds the PUBLIC key only: the private key appears nowhere in the database
        assert priv not in json.dumps([tuple(r) for t in ("secure_agents", "agent_enrollments", "audit_events") for r in c.execute(text(f"select * from {t}"))], default=str)
    with pytest.raises(RuntimeError, match="invalid, expired or already used"):  # the token worked exactly once
        enroll(api.base, tok["token"], "alpha", str(d / "c2.json"), str(d / "k2"))
    assert api.get("/agents").json()["pending"] == [] and cfg["allowed_types"] == [] and cfg["allowed_hosts"] == []  # default policy = deny everything


def test_enrolment_refuses_expired_unknown_stolen_name_and_bad_proof(api, tmp_path):
    d = tmp_path / "x"; d.mkdir()
    tok = api.new_token("beta", ttl=5)
    with Session(api.eng) as db:
        e = db.query(m.AgentEnrollment).one()
        e.expires_at = datetime.utcnow() - timedelta(minutes=1)
        db.commit()
    for kw in (dict(token=tok["token"], name="beta"), dict(token="udi_enr_unknown", name="beta")):
        with pytest.raises(RuntimeError, match="invalid, expired or already used"):
            enroll(api.base, kw["token"], kw["name"], str(d / "c.json"), str(d / "k"))
    good = api.new_token("gamma")
    with pytest.raises(RuntimeError, match="proof of key possession failed"):  # a name the admin did not approve
        enroll(api.base, good["token"], "evil-name", str(d / "c.json"), str(d / "k"))
    priv, pub = P.generate_keypair()
    other_priv, _ = P.generate_keypair()
    for public_key, proof in ((pub, P.sign(other_priv, f"udi-enroll:{good['token']}:gamma:{pub}".encode())),  # signed with a DIFFERENT key
                              ("AAAA", "AAAA"), (pub, "not-base64!!"), (pub, P.sign(priv, b"something else"))):
        r = api.http.post("/agent/enroll", json={"token": good["token"], "name": "gamma", "public_key": public_key, "proof": proof})
        assert r.status_code == 400, (public_key[:8], r.text)
    assert api.get("/agents").json()["items"] == []  # nothing was created by any failed attempt
    ok = api.http.post("/agent/enroll", json={"token": good["token"], "name": "gamma", "public_key": pub, "proof": P.sign(priv, f"udi-enroll:{good['token']}:gamma:{pub}".encode())})
    assert ok.status_code == 200 and api.http.post("/agent/enroll", json={"token": good["token"], "name": "gamma", "public_key": pub, "proof": "x"}).status_code == 400
    assert api.http.post("/agent/enroll", json={"name": "x"}).status_code == 400
    codes = [api.http.post("/agent/enroll", json={"token": "t", "name": "n", "public_key": pub, "proof": "p"}).status_code for _ in range(14)]
    assert 429 in codes  # enrolment guessing is rate limited


def test_concurrent_enrolments_with_one_token_create_exactly_one_agent(api, tmp_path):
    import threading
    tok = api.new_token("race")
    results = []

    def go(i):
        d = tmp_path / f"r{i}"; d.mkdir()
        try:
            enroll(api.base, tok["token"], "race", str(d / "c.json"), str(d / "k"))
            results.append("ok")
        except RuntimeError:
            results.append("refused")
    ts = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert results.count("ok") == 1 and len(api.get("/agents").json()["items"]) == 1


# ------------------------------------------------------------------ request authentication
def test_signed_requests_are_authenticated_and_every_failure_looks_identical(api, tmp_path):
    aid, priv, _ = raw_agent(api, tmp_path)
    assert signed_post(api, "/agent/heartbeat", {"version": "1.0.0"}, priv, aid).status_code == 200
    bad = []
    # wrong key, unknown agent, tampered body, stale timestamp, future timestamp, missing headers
    bad.append(signed_post(api, "/agent/heartbeat", {}, P.generate_keypair()[0], aid))
    bad.append(signed_post(api, "/agent/heartbeat", {}, priv, "00000000-0000-0000-0000-000000000000"))
    raw = b'{"version":"1.0.0"}'
    h = {**P.sign_request(priv, aid, "POST", "/api/v1/agent/heartbeat", raw), "Content-Type": "application/json"}
    bad.append(api.http.post("/agent/heartbeat", content=b'{"version":"9.9.9"}', headers=h))
    bad.append(signed_post(api, "/agent/heartbeat", {}, priv, aid, ts=time.time() - 600))
    bad.append(signed_post(api, "/agent/heartbeat", {}, priv, aid, ts=time.time() + 600))
    bad.append(api.http.post("/agent/heartbeat", json={}))
    bad.append(api.http.post("/agent/poll", content=b"{}", headers={"Authorization": "Bearer " + api.admin["Authorization"][7:]}))  # a USER token is not an agent
    assert [b.status_code for b in bad] == [401] * 7
    assert len({b.text for b in bad}) == 1  # no oracle: the reason is never revealed
    assert api.get("/agents").json()["items"][0]["version"] == "1.0.0"  # the tampered request did not change anything


def test_replayed_requests_are_rejected(api, tmp_path):
    aid, priv, _ = raw_agent(api, tmp_path)
    raw = b"{}"
    h = {**P.sign_request(priv, aid, "POST", "/api/v1/agent/heartbeat", raw), "Content-Type": "application/json"}
    assert api.http.post("/agent/heartbeat", content=raw, headers=h).status_code == 200
    assert api.http.post("/agent/heartbeat", content=raw, headers=h).status_code == 401  # identical request: nonce already used
    h2 = {**P.sign_request(priv, aid, "POST", "/api/v1/agent/heartbeat", raw), "Content-Type": "application/json"}
    assert api.http.post("/agent/heartbeat", content=raw, headers=h2).status_code == 200  # a fresh nonce is fine
    # a request signed for one endpoint cannot be replayed against another
    hp = {**P.sign_request(priv, aid, "POST", "/api/v1/agent/heartbeat", raw), "Content-Type": "application/json"}
    assert api.http.post("/agent/poll", content=raw, headers=hp).status_code == 401


def test_agent_endpoints_are_unavailable_without_a_server_signing_key(tmp_path):
    import udi.api.app as app_mod
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from udi.platform.bootstrap import bootstrap
    from udi.platform.security import InMemorySecrets
    url = f"sqlite:///{(tmp_path / 'n.db').as_posix()}"
    eng = create_engine(url)
    m.Base.metadata.create_all(eng)
    from udi.engine.store import md
    md.create_all(eng)
    with Session(eng) as s:
        bootstrap(s, "acme", "Acme", "admin@acme.com", "correct-horse-battery")
    c = TestClient(app_mod.create_app(app_mod.Settings(database_url=url, jwt_secret="x" * 40, secrets=InMemorySecrets())), raise_server_exceptions=False)
    tok = c.post("/api/v1/auth/login", json={"email": "admin@acme.com", "password": "correct-horse-battery"}).json()["access_token"]
    assert c.post("/api/v1/agents/enrollments", json={"name": "plant-x"}, headers={"Authorization": "Bearer " + tok}).status_code == 503
    assert c.post("/api/v1/agent/poll", json={}).status_code == 503


# ------------------------------------------------------------------ revocation
def test_revocation_takes_effect_immediately_and_is_only_revealed_to_a_valid_agent(api, tmp_path):
    rt = api.start_agent(tmp_path)
    aid, priv = rt.agent_id, rt.priv
    assert api.post(f"/agents/{aid}/revoke").json()["status"] == "REVOKED"
    deadline = time.time() + 10
    while not rt._stop.is_set() and time.time() < deadline:
        time.sleep(0.1)
    assert rt._stop.is_set()  # the agent saw 403 AGENT_REVOKED and shut itself down
    r = signed_post(api, "/agent/heartbeat", {}, priv, aid)
    assert r.status_code == 403 and r.json()["error"]["code"] == "AGENT_REVOKED"
    assert signed_post(api, "/agent/heartbeat", {}, P.generate_keypair()[0], aid).status_code == 401  # an impostor learns nothing
    assert api.post(f"/agents/{aid}/revoke").status_code == 409
    acts = [e["action"] for e in api.get("/audit").json()["items"]]
    assert "agent.enrolled" in acts and "agent.revoke" in acts
    assert api.put("/connections/x/environments/DEV", {"settings": {}, "agent_id": aid}).status_code in (404, 422)


def test_revocation_fails_queued_instructions(api, tmp_path):
    rt = api.start_agent(tmp_path, start=False)  # enrolled but not running
    with Session(api.eng) as db:
        db.add(m.AgentRpc(id="r1", agent_id=rt.agent_id, org_id="o", op="x", payload="{}", status="PENDING", expires_at=datetime.utcnow() + timedelta(hours=1)))
        db.add(m.AgentRpc(id="r2", agent_id=rt.agent_id, org_id="o", op="x", payload="{}", status="DELIVERED", expires_at=datetime.utcnow() + timedelta(hours=1)))
        db.commit()
    api.post(f"/agents/{rt.agent_id}/revoke")
    with Session(api.eng) as db:
        assert {(r.status, r.error_code) for r in db.query(m.AgentRpc)} == {("FAILED", "AGENT_REVOKED")}


# ------------------------------------------------------------------ key rotation
def test_key_rotation_has_an_overlap_window_then_the_old_key_stops_working(api, tmp_path):
    rt = api.start_agent(tmp_path)
    aid, old_priv = rt.agent_id, rt.priv
    old_fp = api.get("/agents").json()["items"][0]["fingerprint"]
    rt.rotate_key()
    new_priv = open(rt.cfg["private_key_file"]).read().strip()
    assert new_priv != old_priv and rt.priv == new_priv
    a = api.get("/agents").json()["items"][0]
    assert a["fingerprint"] != old_fp and a["key_rotated_at"]
    assert signed_post(api, "/agent/heartbeat", {}, new_priv, aid).status_code == 200  # new key works
    assert signed_post(api, "/agent/heartbeat", {}, old_priv, aid).status_code == 200  # old key still works inside the grace window
    with Session(api.eng) as db:  # grace elapses
        ag = db.get(m.SecureAgent, aid)
        ag.prev_valid_until = datetime.utcnow() - timedelta(seconds=1)
        db.commit()
    assert signed_post(api, "/agent/heartbeat", {}, old_priv, aid).status_code == 401  # a leaked old key is now useless
    assert signed_post(api, "/agent/heartbeat", {}, new_priv, aid).status_code == 200
    assert signed_post(api, "/agent/rotate", {"new_public_key": P.public_from_private(new_priv)}, new_priv, aid).status_code == 400  # cannot "rotate" to the same key
    assert signed_post(api, "/agent/rotate", {"new_public_key": "short"}, new_priv, aid).status_code == 400
    time.sleep(2.5)
    assert next(x for x in api.get("/agents").json()["items"] if x["id"] == aid)["online"]  # the running agent kept working across the rotation
    assert "agent.key_rotated" in [e["action"] for e in api.get("/audit").json()["items"]]


def test_the_server_recommends_rotation_when_a_key_is_old(tmp_path):
    set_policy_for_tests(EgressPolicy())
    api = LiveApi(tmp_path, agent_key_max_age_days=0)
    try:
        aid, priv, _ = raw_agent(api, tmp_path)
        assert signed_post(api, "/agent/heartbeat", {"version": "1.0.0"}, priv, aid).json()["rotate_recommended"] is True
    finally:
        api.close()
        set_policy_for_tests(None)


# ------------------------------------------------------------------ versions
def test_outdated_agents_are_flagged_and_refused_new_work(tmp_path):
    set_policy_for_tests(EgressPolicy())
    api = LiveApi(tmp_path, agent_min_version="2.0.0")
    try:
        aid, priv, _ = raw_agent(api, tmp_path)
        hb = signed_post(api, "/agent/heartbeat", {"version": "1.0.0"}, priv, aid).json()
        assert hb["upgrade_required"] is True and hb["min_version"] == "2.0.0"
        a = api.get("/agents").json()["items"][0]
        assert a["outdated"] is True and a["online"] is True
        from udi.agent.gateway import get_gateway
        from udi.sdk import ConnectorError
        with api.eng.connect() as conn:
            org = conn.execute(text("select org_id from secure_agents")).scalar()
        with pytest.raises(ConnectorError) as e:
            get_gateway().call(aid, org, "test_connection", "csv", {}, {}, {}, timeout=2)
        assert e.value.code == "AGENT_OUTDATED" and not e.value.retryable and "2.0.0" in str(e.value)
    finally:
        api.close()
        set_policy_for_tests(None)


# ------------------------------------------------------------------ admin API: permissions and isolation
def test_agent_administration_permissions_and_organisation_isolation(api, tmp_path):
    rt = api.start_agent(tmp_path)
    op, designer = api.user("op@acme.com", "Operator"), api.user("d@acme.com", "Designer")
    for h in (op, designer):
        assert api.post("/agents/enrollments", {"name": "zzz"}, headers=h).status_code == 403
        assert api.get("/agents", headers=h).status_code == 403
        assert api.post(f"/agents/{rt.agent_id}/revoke", headers=h).status_code == 403
        assert api.get(f"/agents/{rt.agent_id}/activity", headers=h).status_code == 403
    assert api.get("/agents/available", headers=op).status_code == 403  # connection.manage is required to pick an agent
    assert [a["name"] for a in api.get("/agents/available").json()["items"]] == ["plant-1"]
    other = api.other
    assert api.get("/agents", headers=other).json()["items"] == []
    assert api.post(f"/agents/{rt.agent_id}/revoke", headers=other).status_code == 404
    assert api.get(f"/agents/{rt.agent_id}/activity", headers=other).status_code == 404
    assert api.get("/agents/available", headers=other).json()["items"] == []
    assert api.post("/agents/enrollments", {"name": "plant-1"}).status_code == 409  # unique per organisation
    assert api.post("/agents/enrollments", {"name": "plant-1"}, headers=other).status_code == 201  # but another org may reuse a name
    for bad in ("", "a", "../x", "a;b"):
        assert api.post("/agents/enrollments", {"name": bad}).status_code == 422
    pending = api.get("/agents").json()["pending"]
    assert len(pending) == 0 or all("token" not in p for p in pending)
    e = api.new_token("cancel-me")
    eid = next(p["id"] for p in api.get("/agents").json()["pending"] if p["name"] == "cancel-me")
    assert api.http.delete(f"/agents/enrollments/{eid}", headers=api.admin).status_code == 204
    d = tmp_path / "c"; d.mkdir()
    with pytest.raises(RuntimeError):
        enroll(api.base, e["token"], "cancel-me", str(d / "c.json"), str(d / "k"))


# ------------------------------------------------------------------ connection binding rules
def test_binding_a_connection_to_an_agent_keeps_credentials_off_the_control_plane(api, tmp_path):
    rt = api.start_agent(tmp_path)
    assert api.post("/connections", {"code": "crm", "name": "crm", "connector_type": "rest"}).status_code == 201
    base = {"settings": {"base_url": "https://crm.internal.example"}}
    r = api.put("/connections/crm/environments/DEV", {**base, "agent_id": rt.agent_id, "secrets": {"token": "CLOUD-SECRET"}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "AGENT_SECRETS_LOCAL"
    assert api.put("/connections/crm/environments/DEV", {**base, "secret_refs": {"token": "crm-token"}}).status_code == 422  # refs need an agent
    for k, ref in (("token", "../x"), ("token", "a b"), ("1bad", "ok"), ("token", "")):
        assert api.put("/connections/crm/environments/DEV", {**base, "agent_id": rt.agent_id, "secret_refs": {k: ref}}).status_code == 422, (k, ref)
    assert api.put("/connections/crm/environments/DEV", {**base, "agent_id": "nope"}).status_code == 422
    foreign = api.post("/agents/enrollments", {"name": "theirs"}, headers=api.other).json()["token"]
    d = tmp_path / "f"; d.mkdir()
    fid = enroll(api.base, foreign, "theirs", str(d / "c.json"), str(d / "k"))["agent_id"]
    assert api.put("/connections/crm/environments/DEV", {**base, "agent_id": fid}).status_code == 422  # another organisation's agent
    ok = api.put("/connections/crm/environments/DEV", {**base, "agent_id": rt.agent_id, "secret_refs": {"token": "crm-token"}})
    assert ok.status_code == 200
    env = api.get("/connections").json()["items"][0]["environments"][0]
    assert env["agent_name"] == "plant-1" and env["secret_refs"] == {"token": "crm-token"} and env["has_secret"] is False
    # moving a connection that HAD cloud-stored secrets onto an agent erases them from the control plane
    api.post("/connections", {"code": "old", "name": "old", "connector_type": "rest"})
    api.put("/connections/old/environments/DEV", {"settings": {"base_url": "https://x.example"}, "secrets": {"token": "WAS-IN-THE-CLOUD"}})
    assert api.get("/connections").json()["items"][1]["environments"][0]["has_secret"] is True
    api.put("/connections/old/environments/DEV", {"settings": {"base_url": "https://x.example"}, "agent_id": rt.agent_id, "secret_refs": {"token": "old-token"}})
    assert api.get("/connections").json()["items"][1]["environments"][0]["has_secret"] is False
    assert all("WAS-IN-THE-CLOUD" not in json.dumps(v) for v in api.secrets._d.values())
    # unbinding returns to cloud-side handling
    assert api.put("/connections/old/environments/DEV", {"settings": {"base_url": "https://x.example"}}).status_code == 200
    assert api.get("/connections").json()["items"][1]["environments"][0]["agent_id"] is None


def test_the_internal_remote_type_cannot_be_created_or_listed_and_reserved_settings_are_refused(api):
    types = [t["connector_type"] for t in api.get("/connector-types").json()["items"]]
    assert "remote" not in types and {"rest", "csv", "sftp", "fusion"} <= set(types)
    assert api.post("/connections", {"code": "rr", "name": "rr", "connector_type": "remote"}).status_code == 422
    assert api.post("/connections", {"code": "cc", "name": "cc", "connector_type": "csv"}).status_code == 201
    for k in ("_agent_id", "_real_type", "_settings", "_org_id"):
        r = api.put("/connections/cc/environments/DEV", {"settings": {k: "x"}})
        assert r.status_code == 422 and r.json()["error"]["code"] == "RESERVED_SETTING", k

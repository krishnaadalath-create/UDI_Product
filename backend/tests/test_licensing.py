"""Licensing: signed artifact rules (unit) and enforcement through the real API."""
import json
import subprocess
import sys
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from test_api import FLOW, PW, V1, ctx, login, make_user, setup_flow  # noqa: F401
from udi.api.app import Settings, create_app
from udi.engine.store import Store
from udi.licensing import core
from udi.platform import licence as lic
from udi.platform import models as m


def iso(dt):
    return dt.replace(microsecond=0).isoformat() + "Z"


NOW = core.utcnow()


def payload(**o):
    p = dict(licence_id="LIC-1", licensee="Acme Corp", org_code="acme", domains=["acme.com"], max_environments=5, worker_capacity=3,
             connectors=["csv", "rest"], not_before=iso(NOW - timedelta(days=1)), not_after=iso(NOW + timedelta(days=30)),
             grace_days=0, issued_at=iso(NOW - timedelta(hours=1)))
    p.update(o)
    return p


@pytest.fixture(scope="module")
def keys():
    return core.generate_keypair()


@pytest.fixture(scope="module")
def other_keys():
    return core.generate_keypair()


# ---------------------------------------------------------------- unit: the artifact
def test_round_trip_and_the_fields_the_requirements_name(keys):
    priv, pub = keys
    a = core.sign(priv, payload())
    l = core.verify(a, [pub])
    assert (l.licence_id, l.licensee, l.org_code, l.domains, l.max_environments, l.worker_capacity, l.connectors) == \
           ("LIC-1", "Acme Corp", "acme", ("acme.com",), 5, 3, ("csv", "rest"))
    assert l.kid == core.key_id(pub) and a.startswith("UDI-LIC1.")


def test_any_change_to_the_signed_payload_breaks_the_signature(keys):
    priv, pub = keys
    a = core.sign(priv, payload())
    head, body, sig = a.split(".")
    raw = json.loads(core._b64d(body))
    raw["worker_capacity"] = 9999
    forged = head + "." + core._b64e(json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()) + "." + sig
    with pytest.raises(core.LicenceError) as e:
        core.verify(forged, [pub])
    assert e.value.code == "BAD_SIGNATURE"
    flipped = a[:-3] + ("AAA" if not a.endswith("AAA") else "BBB")
    with pytest.raises(core.LicenceError):
        core.verify(flipped, [pub])


def test_wrong_key_no_key_and_rotation(keys, other_keys):
    priv, pub = keys
    a = core.sign(priv, payload())
    with pytest.raises(core.LicenceError) as e:
        core.verify(a, [other_keys[1]])
    assert e.value.code == "BAD_SIGNATURE"
    with pytest.raises(core.LicenceError) as e:
        core.verify(a, [])
    assert e.value.code == "NO_TRUST_KEY"
    assert core.verify(a, [other_keys[1], pub]).licence_id == "LIC-1"  # either key in the trusted set is enough (rotation)
    with pytest.raises(core.LicenceError) as e:
        core.verify(a, ["not-a-key"])
    assert e.value.code == "BAD_TRUST_KEY"


@pytest.mark.parametrize("bad", [
    dict(licence_id="bad id!"), dict(licensee=""), dict(org_code=""), dict(domains=[]), dict(domains=["not a domain"]), dict(domains=["*", "acme.com"]),
    dict(max_environments=0), dict(max_environments=True), dict(max_environments="3"), dict(worker_capacity=-1), dict(connectors=[]),
    dict(connectors=["REST!"]), dict(not_after="2020-01-01"), dict(not_before=iso(NOW + timedelta(days=60))), dict(grace_days=500),
])
def test_an_invalid_licence_cannot_even_be_issued(keys, bad):
    with pytest.raises(core.LicenceError) as e:
        core.sign(keys[0], payload(**bad))
    assert e.value.code == "INVALID_FIELD"


def test_garbage_and_oversized_artifacts_are_rejected_without_crashing(keys):
    for junk in ["", "hello", "UDI-LIC1.", "UDI-LIC1.a.b", "UDI-LIC1.!!!.???", "UDI-LIC1." + "A" * 20000 + ".x", None, 5]:
        with pytest.raises(core.LicenceError):
            core.verify(junk, [keys[1]])
    # validly signed but a different format version
    priv, pub = keys
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import base64
    raw = json.dumps({**payload(), "format": "udi-licence/9"}).encode()
    k = Ed25519PrivateKey.from_private_bytes(base64.b64decode(priv))
    with pytest.raises(core.LicenceError) as e:
        core.verify(core.PREFIX + core._b64e(raw) + "." + core._b64e(k.sign(raw)), [pub])
    assert e.value.code == "UNSUPPORTED_FORMAT"


def test_state_boundaries_and_grace(keys):
    l = core.parse({**payload(grace_days=5), "format": core.FORMAT})
    assert core.state(l, l.not_before - timedelta(seconds=1)) == "NOT_YET_VALID"
    assert core.state(l, l.not_before) == "ACTIVE" and core.state(l, l.not_after) == "ACTIVE"
    assert core.state(l, l.not_after + timedelta(seconds=1)) == "GRACE"
    assert core.state(l, l.not_after + timedelta(days=5)) == "GRACE"
    assert core.state(l, l.not_after + timedelta(days=5, seconds=1)) == "EXPIRED"


def test_domain_matching_is_exact_not_a_suffix_trick(keys):
    l = core.verify(core.sign(keys[0], payload(domains=["acme.com"])), [keys[1]])
    assert l.allows_email("Bob@ACME.com")
    for bad in ("bob@evil-acme.com", "bob@acme.com.evil.io", "bob@sub.acme.com", "nobody"):
        assert not l.allows_email(bad)
    assert core.verify(core.sign(keys[0], payload(domains=["*"])), [keys[1]]).allows_email("x@anything.org")


def test_vendor_cli_round_trip_and_never_overwrites_a_private_key(tmp_path, keys):
    def cli(*a):
        return subprocess.run([sys.executable, "-m", "udi.licensing", *a], capture_output=True, text=True)
    r = cli("keygen", "--out", str(tmp_path))
    assert r.returncode == 0 and (tmp_path / "licence_private.key").exists()
    assert cli("keygen", "--out", str(tmp_path)).returncode != 0  # refuses to clobber the private key
    out = tmp_path / "lic.txt"
    r = cli("issue", "--key", str(tmp_path / "licence_private.key"), "--org-code", "acme", "--licensee", "Acme", "--domain", "acme.com",
            "--environments", "3", "--workers", "2", "--connectors", "csv,rest", "--days", "30", "--out", str(out))
    assert r.returncode == 0, r.stderr
    r = cli("inspect", "--pub", str(tmp_path / "licence_public.key"), str(out))
    assert r.returncode == 0 and "'max_environments': 3" in r.stdout and "ACTIVE" in r.stdout
    assert cli("inspect", "--pub", keys[1], str(out)).returncode == 2  # someone else's key
    assert cli("issue", "--key", str(tmp_path / "licence_private.key"), "--org-code", "acme", "--licensee", "Acme", "--environments", "1",
               "--workers", "1", "--connectors", "*", "--days", "1").returncode == 2  # must say --domain or --any-domain explicitly


def test_config_from_env_enforces_by_default_and_reads_keys(tmp_path, keys):
    assert lic.LicenceConfig().enforce is False  # direct construction (tests/dev) only
    c = lic.LicenceConfig.from_env({})
    assert c.enforce is True and c.public_keys == ()
    f = tmp_path / "k.txt"; f.write_text("# vendor key\n" + keys[1] + "\n")
    c = lic.LicenceConfig.from_env({"UDI_LICENCE_PUBLIC_KEYS": "AAAA, BBBB", "UDI_LICENCE_PUBLIC_KEY_FILE": str(f), "UDI_LICENCE_ENFORCEMENT": "off"})
    assert c.public_keys == ("AAAA", "BBBB", keys[1]) and c.enforce is False


# ---------------------------------------------------------------- API
@pytest.fixture
def lc(ctx, keys):
    """The ctx database, served by an app with licence enforcement ON and the test public key trusted."""
    cfg = lic.LicenceConfig((keys[1],), True)
    app = create_app(Settings(database_url=ctx.url, jwt_secret="x" * 40, secrets=ctx.secrets, login_attempts_per_minute=50, inline_worker=True, licence=cfg))
    cl = TestClient(app, raise_server_exceptions=False)

    class L:
        client, eng, dev, test, url, secrets = cl, ctx.eng, ctx.dev, ctx.test, ctx.url, ctx.secrets
        priv, pub, config = keys[0], keys[1], cfg

        @staticmethod
        def issue(**o):
            return core.sign(keys[0], payload(**o))
    return L


def install(lc, admin, **o):
    return lc.client.post(f"{V1}/licence", json={"artifact": lc.issue(**o)}, headers=admin)


def code(r):
    return r.json().get("error", {}).get("code")


def test_without_a_licence_capacity_features_are_refused_but_the_licence_can_be_installed(lc, ctx):
    admin = login(lc)
    st = lc.client.get(f"{V1}/licence", headers=admin).json()
    assert st["state"] == "UNLICENSED" and st["enforcement"] is True and st["licence"] is None and st["can_manage"] is True
    assert code(lc.client.post(f"{V1}/environments", json={"code": "UAT", "name": "UAT"}, headers=admin)) == "LICENCE_REQUIRED"
    assert code(lc.client.post(f"{V1}/users", json={"email": "x@acme.com", "password": PW + "!"}, headers=admin)) == "LICENCE_REQUIRED"
    assert code(lc.client.post(f"{V1}/connections", json={"code": "files", "name": "F", "connector_type": "csv"}, headers=admin)) == "LICENCE_REQUIRED"
    assert lc.client.get(f"{V1}/flows", headers=admin).status_code == 200  # reading and designing keep working
    assert install(lc, admin).status_code == 201


def test_install_rules_are_enforced_and_rejections_never_leak_the_artifact(lc, other_keys):
    admin = login(lc)
    forged = core.sign(other_keys[0], payload())
    r = lc.client.post(f"{V1}/licence", json={"artifact": forged}, headers=admin)
    assert r.status_code == 422 and code(r) == "LICENCE_BAD_SIGNATURE" and forged not in r.text
    assert code(install(lc, admin, org_code="someone-else")) == "LICENCE_ORG_MISMATCH"
    assert code(install(lc, admin, not_before=iso(NOW - timedelta(days=9)), not_after=iso(NOW - timedelta(days=2)))) == "LICENCE_EXPIRED"
    assert install(lc, admin).status_code == 201
    assert install(lc, admin).status_code == 409  # same id again
    older = install(lc, admin, licence_id="LIC-OLD", issued_at=iso(NOW - timedelta(days=5)))
    assert older.status_code == 409 and code(older) == "LICENCE_OLDER_LICENCE"
    assert install(lc, admin, licence_id="LIC-2", issued_at=iso(NOW)).status_code == 201
    hist = lc.client.get(f"{V1}/licence/history", headers=admin).json()["items"]
    assert [h["licence_id"] for h in hist] == ["LIC-2", "LIC-1"] and hist[0]["current"] is True and hist[1]["state"] == "SUPERSEDED" and hist[0]["state"] == "ACTIVE"
    audit = lc.client.get(f"{V1}/audit?limit=100", headers=admin).json()["items"]
    acts = [a["action"] for a in audit]
    assert acts.count("licence.install") == 2 and "licence.install_rejected" in acts
    assert "UDI-LIC1" not in json.dumps(audit) and "UDI-LIC1" not in lc.client.get(f"{V1}/licence", headers=admin).text


def test_only_licence_managers_install_and_others_see_status_without_the_user_list(lc):
    admin = login(lc)
    install(lc, admin)
    _, des = make_user(lc, admin, "dana@acme.com", "Designer")
    assert lc.client.post(f"{V1}/licence", json={"artifact": lc.issue(licence_id="L9")}, headers=des).status_code == 403
    assert lc.client.get(f"{V1}/licence/history", headers=des).status_code == 403
    st = lc.client.get(f"{V1}/licence", headers=des).json()
    assert st["state"] == "ACTIVE" and st["can_manage"] is False and isinstance(st["usage"]["users_outside_domain"], int)
    assert lc.client.get(f"{V1}/licence").status_code == 401


def test_environment_limit_domain_and_connector_entitlements(lc):
    admin = login(lc)
    install(lc, admin, max_environments=3, connectors=["csv"], domains=["acme.com"])
    r = lc.client.post(f"{V1}/environments", json={"code": "UAT", "name": "UAT"}, headers=admin)
    assert r.status_code == 403 and code(r) == "LICENCE_LIMIT"  # DEV, TEST, PROD already exist
    install(lc, admin, licence_id="L2", issued_at=iso(NOW), max_environments=4, connectors=["csv"], domains=["acme.com"])
    assert lc.client.post(f"{V1}/environments", json={"code": "UAT", "name": "UAT"}, headers=admin).status_code == 201
    assert code(lc.client.post(f"{V1}/environments", json={"code": "UAT2", "name": "x"}, headers=admin)) == "LICENCE_LIMIT"
    assert code(lc.client.post(f"{V1}/users", json={"email": "bob@evil.com", "password": PW + "!"}, headers=admin)) == "LICENCE_DOMAIN"
    assert lc.client.post(f"{V1}/users", json={"email": "ok@acme.com", "password": PW + "!"}, headers=admin).status_code == 201
    assert code(lc.client.post(f"{V1}/connections", json={"code": "api", "name": "A", "connector_type": "rest"}, headers=admin)) == "LICENCE_CONNECTOR"
    assert lc.client.post(f"{V1}/connections", json={"code": "files", "name": "F", "connector_type": "csv"}, headers=admin).status_code == 201


def deployed_flow(lc, admin):
    setup_flow(lc, admin)
    assert lc.client.post(f"{V1}/flows/emp/publish", headers=admin).status_code == 200
    assert lc.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "DEV"}, headers=admin).status_code == 201


def test_an_entitled_integration_runs_and_losing_the_connector_stops_it(lc):
    admin = login(lc)
    install(lc, admin)
    deployed_flow(lc, admin)
    r = lc.client.post(f"{V1}/executions", json={"flow": "emp", "environment": "DEV", "version": 1}, headers=admin)
    assert r.status_code == 202 and r.json()["status"] == "SUCCEEDED" and (lc.dev / "out.csv").exists()
    install(lc, admin, licence_id="L2", issued_at=iso(NOW), connectors=["rest"])  # renewed WITHOUT csv
    r = lc.client.post(f"{V1}/executions", json={"flow": "emp", "environment": "DEV", "version": 1}, headers=admin)
    assert r.status_code == 403 and code(r) == "LICENCE_CONNECTOR" and "'csv'" in r.json()["error"]["message"]
    assert code(lc.client.post(f"{V1}/connections/files/test?environment=DEV", headers=admin)) == "LICENCE_CONNECTOR"
    pv = lc.client.post(f"{V1}/flows/preview", json={"environment": "DEV", "node": "s", "definition": FLOW}, headers=admin)
    assert code(pv) == "LICENCE_CONNECTOR"
    usage = lc.client.get(f"{V1}/licence", headers=admin).json()["usage"]
    assert usage["connectors_outside_licence"] == ["csv"]  # tells the admin exactly what is now out of licence


def test_worker_capacity_limits_concurrent_executions_and_frees_up(lc):
    admin = login(lc)
    install(lc, admin, worker_capacity=1)
    deployed_flow(lc, admin)
    with Session(lc.eng) as s:
        org_id = s.scalar(select(m.User.org_id).where(m.User.email == "admin@acme.com"))
    st = Store(lc.eng, create_tables=False)
    held = st.create_run("other", 1, "{}", ["t"], environment_code="TEST", org_id=org_id, status="RUNNING")
    r = lc.client.post(f"{V1}/executions", json={"flow": "emp", "environment": "DEV", "version": 1}, headers=admin)
    assert r.status_code == 403 and code(r) == "LICENCE_LIMIT" and "capacity" in r.json()["error"]["message"]
    assert lc.client.get(f"{V1}/licence", headers=admin).json()["usage"]["worker_slots"] == 1
    st.set_run_status(held, "SUCCEEDED")
    assert lc.client.post(f"{V1}/executions", json={"flow": "emp", "environment": "DEV", "version": 1}, headers=admin).status_code == 202


def test_grace_period_keeps_working_then_expiry_blocks_until_renewed(lc):
    admin = login(lc)
    deployed_licence = lc.issue(not_before=iso(NOW - timedelta(days=40)), not_after=iso(NOW - timedelta(days=2)), grace_days=5)
    with Session(lc.eng) as s:  # installed in the past (the API refuses to install an already-expired one)
        uid = s.scalar(select(m.User.id).where(m.User.email == "admin@acme.com")); org = s.scalar(select(m.User.org_id).where(m.User.id == uid))
        s.add(m.LicenceRecord(org_id=org, licence_id="LIC-1", artifact=deployed_licence, installed_by=uid, installed_at=core.utcnow() - timedelta(hours=2))); s.commit()
    st = lc.client.get(f"{V1}/licence", headers=admin).json()
    assert st["state"] == "GRACE" and st["days_remaining"] is not None
    assert lc.client.post(f"{V1}/environments", json={"code": "UAT", "name": "UAT"}, headers=admin).status_code == 201  # still entitled in grace
    with Session(lc.eng) as s:
        s.add(m.LicenceRecord(org_id=org, licence_id="LIC-OLDER", installed_by=uid, installed_at=core.utcnow() - timedelta(hours=1),
                              artifact=lc.issue(licence_id="LIC-OLDER", not_before=iso(NOW - timedelta(days=60)), not_after=iso(NOW - timedelta(days=30)), grace_days=1)))
        s.commit()
    assert lc.client.get(f"{V1}/licence", headers=admin).json()["state"] == "EXPIRED"
    assert code(lc.client.post(f"{V1}/environments", json={"code": "UAT3", "name": "x"}, headers=admin)) == "LICENCE_REQUIRED"
    assert install(lc, admin, licence_id="LIC-RENEW", issued_at=iso(NOW + timedelta(days=1))).status_code == 201  # renewal always possible
    assert lc.client.get(f"{V1}/licence", headers=admin).json()["state"] == "ACTIVE"


def test_a_tampered_database_row_grants_nothing(lc):
    admin = login(lc)
    install(lc, admin, worker_capacity=1, max_environments=3)
    with lc.eng.begin() as c:  # an attacker with raw DB access rewrites the payload but cannot re-sign it
        art = c.execute(text("select artifact from licences")).scalar_one()
        head, body, sig = art.split(".")
        raw = json.loads(core._b64d(body)); raw["max_environments"] = 999
        forged = head + "." + core._b64e(json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()) + "." + sig
        c.execute(text("update licences set artifact=:a"), {"a": forged})
    st = lc.client.get(f"{V1}/licence", headers=admin).json()
    assert st["state"] == "INVALID" and "BAD_SIGNATURE" in st["problem"] and st["licence"] is None
    assert code(lc.client.post(f"{V1}/environments", json={"code": "UAT", "name": "UAT"}, headers=admin)) == "LICENCE_REQUIRED"


def test_a_licence_for_another_organisation_is_not_honoured_even_if_signed(lc):
    admin = login(lc)
    with Session(lc.eng) as s:
        org = s.scalar(select(m.User.org_id).where(m.User.email == "admin@acme.com")); uid = s.scalar(select(m.User.id).where(m.User.email == "admin@acme.com"))
        s.add(m.LicenceRecord(org_id=org, licence_id="X", installed_by=uid, artifact=lc.issue(licence_id="X", org_code="other"))); s.commit()
    st = lc.client.get(f"{V1}/licence", headers=admin).json()
    assert st["state"] == "INVALID" and "ORG_MISMATCH" in st["problem"]
    other = login(lc, "admin@other.com")
    assert lc.client.get(f"{V1}/licence", headers=other).json()["state"] == "UNLICENSED"  # licences are per organisation


def test_with_enforcement_off_nothing_is_restricted_and_the_status_says_so(ctx):
    admin = login(ctx)
    st = ctx.client.get(f"{V1}/licence", headers=admin).json()
    assert st["enforcement"] is False and st["state"] == "UNLICENSED"
    assert ctx.client.post(f"{V1}/environments", json={"code": "UAT", "name": "UAT"}, headers=admin).status_code == 201


def test_licence_records_are_append_only(lc):
    admin = login(lc)
    install(lc, admin)
    with Session(lc.eng) as s:
        r = s.scalar(select(m.LicenceRecord)); r.artifact = "x"
        with pytest.raises(m.ImmutableError):
            s.commit()
        s.rollback()
        s.delete(s.scalar(select(m.LicenceRecord)))
        with pytest.raises(m.ImmutableError):
            s.commit()


def test_scheduler_run_now_is_refused_under_an_invalid_licence(lc, ctx):
    admin = login(lc)
    install(lc, admin)
    deployed_flow(lc, admin)
    r = lc.client.post(f"{V1}/schedules", json={"name": "n", "flow": "emp", "environment": "DEV", "kind": "interval", "spec": {"every": 1, "unit": "hours"}}, headers=admin)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    install(lc, admin, licence_id="L2", issued_at=iso(NOW), connectors=["rest"])
    r = lc.client.post(f"{V1}/schedules/{sid}/run-now", headers=admin)
    assert r.status_code == 403 and code(r) == "LICENCE_CONNECTOR"
    hist = lc.client.get(f"{V1}/schedules/{sid}/history", headers=admin).json()
    assert "csv" in json.dumps(hist) and "ERROR" in json.dumps(hist)  # the refusal is recorded in the schedule's history


def test_the_scheduler_process_enforces_the_licence_too(lc):
    from udi.jobs import MemoryQueue
    from udi.scheduling.service import Scheduler
    admin = login(lc)
    install(lc, admin)
    deployed_flow(lc, admin)
    sid = lc.client.post(f"{V1}/schedules", json={"name": "n", "flow": "emp", "environment": "DEV", "kind": "interval", "spec": {"every": 1, "unit": "hours"}},
                         headers=admin).json()["id"]
    def due():
        with lc.eng.begin() as c:
            c.execute(text("update schedules set next_run_at=:t where id=:i"), {"t": core.utcnow() - timedelta(seconds=30), "i": sid})
    due()
    q = MemoryQueue()
    ok = Scheduler(lc.eng, q, lc.secrets, licence=lc.config).tick()
    assert ok["fired"] == 1 and q.stats()["ready"] == 1  # licensed: it fires
    with lc.eng.begin() as c:
        c.execute(text("update execution_runs set status='SUCCEEDED'"))
    install(lc, admin, licence_id="L2", issued_at=iso(NOW), connectors=["rest"])
    due()
    bad = Scheduler(lc.eng, q, lc.secrets, licence=lc.config).tick()
    assert bad["fired"] == 0 and bad["errors"] == 1 and q.stats()["ready"] == 1  # nothing new queued
    hist = lc.client.get(f"{V1}/schedules/{sid}/history", headers=admin).json()
    assert "does not include" in json.dumps(hist)

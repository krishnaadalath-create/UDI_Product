"""S3-compatible artifact store. Tests run against `moto` serving the real S3 protocol over HTTP (an independent implementation,
not something written for these tests), and the SAME conformance tests run against the local store to prove the two backends behave alike."""
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import boto3
import pytest
from moto.server import ThreadedMotoServer

from test_api import V1, ctx, login, make_user, setup_flow  # noqa: F401
from udi.artifacts import ArtifactError, LocalArtifactStore, build_store, set_store_for_tests
from udi.object_store import S3ArtifactStore, S3Settings

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def moto_url():
    port = free_port()
    srv = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    srv.start()
    yield f"http://127.0.0.1:{port}"
    srv.stop()


_n = [0]


@pytest.fixture
def bucket(moto_url):
    _n[0] += 1
    name = f"udi-test-{_n[0]}-{os.getpid()}"
    boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1").create_bucket(Bucket=name)
    return name


def make(moto_url, bucket, **kw):
    kw.setdefault("path_style", True)
    return S3ArtifactStore(S3Settings(bucket=bucket, endpoint_url=moto_url, allow_insecure=True, **kw))


@pytest.fixture(params=["local", "s3"])
def store(request, tmp_path, moto_url, bucket):
    return LocalArtifactStore(tmp_path / "root") if request.param == "local" else make(moto_url, bucket, prefix="udi")


# ---------------------------------------------------------------- conformance: both backends behave the same
def test_put_get_overwrite_exists_delete(store):
    info = store.put("runs/r1/t/a.csv", b"1")
    assert info.path == "runs/r1/t/a.csv" and info.size == 1
    store.put("runs/r1/t/b.json", b"{}")
    store.put("runs/r1/t/a.csv", b"22")  # overwrite replaces the whole object
    assert store.get("runs/r1/t/a.csv") == b"22" and store.exists("runs/r1/t/b.json") and not store.exists("runs/r1/t/zzz")
    store.delete("runs/r1/t/a.csv"); store.delete("runs/r1/t/a.csv")  # idempotent
    assert not store.exists("runs/r1/t/a.csv")


def test_binary_empty_and_large_payloads_round_trip_exactly(store):
    blob = bytes(range(256)) * 20000  # 5 MB of every byte value
    store.put("blob/x.bin", blob); store.put("blob/empty.txt", b"")
    assert store.get("blob/x.bin") == blob and store.get("blob/empty.txt") == b"" and store.exists("blob/empty.txt")


def test_list_is_recursive_sorted_exact_and_does_not_confuse_similar_prefixes(store):
    for p in ("runs/1/a.txt", "runs/1/sub/b.txt", "runs/10/c.txt", "other/d.txt"):
        store.put(p, p.encode())
    assert [a.path for a in store.list("runs/1")] == ["runs/1/a.txt", "runs/1/sub/b.txt"]  # 'runs/10' is not under 'runs/1'
    assert [a.path for a in store.list("runs")] == ["runs/1/a.txt", "runs/1/sub/b.txt", "runs/10/c.txt"]
    assert store.list("runs/none") == [] and [(a.path, a.size) for a in store.list("other")] == [("other/d.txt", 11)]


def test_delete_prefix_removes_only_that_prefix(store):
    for p in ("runs/1/a", "runs/1/b/c", "runs/2/a"):
        store.put(p, b"x")
    store.delete_prefix("runs/1")
    assert [a.path for a in store.list("runs")] == ["runs/2/a"]


def test_missing_things_are_clean_artifact_errors(store):
    with pytest.raises(ArtifactError, match="not found"):
        store.get("nope/x.csv")
    store.put("runs/r1/t/a.txt", b"x")
    for d in ("runs", "runs/r1"):  # a 'directory' is not an artifact
        with pytest.raises(ArtifactError, match="not found"):
            store.get(d)
        assert store.exists(d) is False


@pytest.mark.parametrize("bad", ["../x", "a/../../b", "/etc/passwd", "C:/x", "a/./b", "", "a b/c", "a/b;c", "..", "a\\..\\b"])
def test_unsafe_paths_are_refused_before_any_request_is_made(store, bad):
    for op in (lambda: store.put(bad, b"x"), lambda: store.get(bad), lambda: store.exists(bad), lambda: store.delete(bad)):
        with pytest.raises(ArtifactError):
            op()


def test_the_listing_of_a_busy_prefix_is_complete_beyond_one_page(store):
    if isinstance(store, S3ArtifactStore):
        store.PAGE = 7  # S3 pages at 1000 keys; a small page exercises the same continuation-token loop without writing thousands of objects
    for i in range(30):
        store.put(f"many/{i:05d}.txt", b"x")
    got = store.list("many")
    assert [a.path for a in got] == [f"many/{i:05d}.txt" for i in range(30)]  # complete, ordered, no duplicates across pages
    if isinstance(store, S3ArtifactStore):
        store.delete_prefix("many")  # batch delete across pages too
        assert store.list("many") == []


def test_concurrent_writers_to_different_and_the_same_key_never_corrupt(store):
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda i: store.put(f"c/{i}.txt", str(i).encode() * 1000), range(40)))
    assert all(store.get(f"c/{i}.txt") == str(i).encode() * 1000 for i in range(40))
    payloads = [bytes([i]) * 50000 for i in range(8)]
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda b: store.put("c/same.bin", b), payloads))
    assert store.get("c/same.bin") in payloads  # one whole winner, never a mixture


# ---------------------------------------------------------------- S3-specific behaviour
def test_prefix_isolates_two_installations_sharing_one_bucket(moto_url, bucket):
    a, b = make(moto_url, bucket, prefix="tenant-a"), make(moto_url, bucket, prefix="tenant-b")
    a.put("runs/1/x.txt", b"A"); b.put("runs/1/x.txt", b"B")
    assert a.get("runs/1/x.txt") == b"A" and b.get("runs/1/x.txt") == b"B"
    assert [o.path for o in a.list("")] == ["runs/1/x.txt"] and [o.path for o in b.list("runs")] == ["runs/1/x.txt"]
    raw = boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1").list_objects_v2(Bucket=bucket)["Contents"]
    assert sorted(o["Key"] for o in raw) == ["tenant-a/runs/1/x.txt", "tenant-b/runs/1/x.txt"]
    a.delete_prefix("runs")
    assert b.exists("runs/1/x.txt")  # deleting in one prefix never touches the other


def test_every_object_carries_its_sha256_and_a_tampered_object_is_refused_on_read(moto_url, bucket):
    s = make(moto_url, bucket)
    s.put("runs/1/result.json", b'{"imported": 10}')
    c = boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1")
    head = c.head_object(Bucket=bucket, Key="runs/1/result.json")
    import hashlib
    assert head["Metadata"]["sha256"] == hashlib.sha256(b'{"imported": 10}').hexdigest()
    c.put_object(Bucket=bucket, Key="runs/1/result.json", Body=b'{"imported": 99}', Metadata={"sha256": head["Metadata"]["sha256"]})  # someone replaces the body
    with pytest.raises(ArtifactError, match="integrity"):
        s.get("runs/1/result.json")
    c.put_object(Bucket=bucket, Key="runs/1/plain.txt", Body=b"written by another tool")  # no checksum metadata: still readable
    assert s.get("runs/1/plain.txt") == b"written by another tool"


def test_server_side_encryption_is_requested_when_configured(moto_url, bucket):
    c = boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1")
    make(moto_url, bucket, sse="AES256").put("e/a.txt", b"x")
    assert c.head_object(Bucket=bucket, Key="e/a.txt")["ServerSideEncryption"] == "AES256"
    kms = make(moto_url, bucket, sse="aws:kms", kms_key_id="alias/udi-test")
    kms.put("e/k.txt", b"x")
    h = c.head_object(Bucket=bucket, Key="e/k.txt")
    assert h["ServerSideEncryption"] == "aws:kms" and "alias/udi-test" in h["SSEKMSKeyId"]


def test_failures_are_credential_free_artifact_errors(moto_url, bucket):
    secret = "SuperSecretKey-1234567890"
    st = S3ArtifactStore(S3Settings(bucket=bucket, endpoint_url=moto_url, allow_insecure=True, path_style=True), access_key="AKIAEXAMPLE", secret_key=secret)
    assert secret not in repr(st) and "AKIAEXAMPLE" not in repr(st)
    gone = make(moto_url, "no-such-bucket-xyz")
    # (exists() cannot tell a missing bucket from a missing key: S3 answers HEAD with a bodyless 404 for both. check() catches a wrong bucket.)
    for op in (lambda: gone.put("a/b.txt", b"x"), lambda: gone.get("a/b.txt"), lambda: gone.list("a"), lambda: gone.delete("a/b.txt")):
        with pytest.raises(ArtifactError) as e:
            op()
        assert "NoSuchBucket" in str(e.value)
        assert moto_url not in str(e.value) and "no-such-bucket-xyz" not in str(e.value)  # neither endpoint nor bucket details leak into the message
    dead = S3ArtifactStore(S3Settings(bucket=bucket, endpoint_url=f"http://127.0.0.1:{free_port()}", allow_insecure=True, connect_timeout=0.5, read_timeout=0.5, max_attempts=1))
    with pytest.raises(ArtifactError) as e:
        dead.put("a.txt", b"x")
    assert "EndpointConnectionError" in str(e.value) or "ConnectError" in str(e.value) or "failed" in str(e.value)


def test_settings_are_validated_and_tls_is_required_by_default():
    ok = dict(bucket="my-bucket")
    S3Settings(**ok)
    S3Settings(**ok, endpoint_url="https://s3.eu-west-1.example.com", sse="aws:kms", kms_key_id="arn:aws:kms:x")
    for bad in (dict(bucket=""), dict(bucket="x"), dict(bucket="Bad_Bucket!"), dict(**ok, endpoint_url="http://minio.local:9000"), dict(**ok, endpoint_url="ftp://x"),
                dict(**ok, sse="DES"), dict(**ok, kms_key_id="k"), dict(**ok, prefix="../x")):
        with pytest.raises(ValueError):
            S3Settings(**bad)
    S3Settings(**ok, endpoint_url="http://127.0.0.1:9000", allow_insecure=True)


def test_configuration_from_environment_selects_the_backend(tmp_path, moto_url, bucket):
    assert isinstance(build_store({"UDI_ARTIFACT_DIR": str(tmp_path / "a")}), LocalArtifactStore)
    st = build_store({"UDI_ARTIFACT_BACKEND": "s3", "UDI_S3_BUCKET": bucket, "UDI_S3_ENDPOINT": moto_url, "UDI_S3_ALLOW_INSECURE": "1", "UDI_S3_PATH_STYLE": "1",
                      "UDI_S3_PREFIX": "/udi/prod/", "UDI_S3_SSE": "AES256", "UDI_S3_ACCESS_KEY_ID": "k", "UDI_S3_SECRET_ACCESS_KEY": "s"})
    assert isinstance(st, S3ArtifactStore) and st.s.prefix == "udi/prod" and st.s.sse == "AES256"
    st.put("x/y.txt", b"1")
    assert st.get("x/y.txt") == b"1"
    for env, msg in (({"UDI_ARTIFACT_BACKEND": "ftp"}, "unknown"), ({"UDI_ARTIFACT_BACKEND": "s3"}, "invalid object-store configuration"),
                     ({"UDI_ARTIFACT_BACKEND": "s3", "UDI_S3_BUCKET": "b" * 5, "UDI_S3_ENDPOINT": "http://x:9"}, "https")):
        with pytest.raises(ArtifactError, match=msg):
            build_store(env)


def test_check_probe_reports_health_and_cleans_up_after_itself(moto_url, bucket):
    s = make(moto_url, bucket)
    r = s.check()
    assert r["ok"] is True and r["steps"] == ["bucket reachable", "write ok", "read-back ok", "delete ok"]
    assert s.list("_udi_probe") == []
    bad = make(moto_url, "missing-bucket-abc").check()
    assert bad["ok"] is False and bad["error"] and bad["steps"] == []
    d = s.describe()
    assert d["backend"] == "s3" and d["bucket"] == bucket and d["endpoint"].startswith("127.0.0.1") and "secret" not in json.dumps(d).lower()


def test_cli_check_exit_codes(moto_url, bucket, tmp_path):
    env = {**os.environ, "UDI_ARTIFACT_BACKEND": "s3", "UDI_S3_BUCKET": bucket, "UDI_S3_ENDPOINT": moto_url, "UDI_S3_ALLOW_INSECURE": "1", "UDI_S3_PATH_STYLE": "1"}
    good = subprocess.run([sys.executable, "-m", "udi.artifacts", "check"], env=env, capture_output=True, text=True)
    assert good.returncode == 0 and json.loads(good.stdout)["ok"] is True
    bad = subprocess.run([sys.executable, "-m", "udi.artifacts", "check"], env={**env, "UDI_S3_BUCKET": "no-bucket-here"}, capture_output=True, text=True)
    assert bad.returncode == 1 and json.loads(bad.stdout)["ok"] is False
    cfg = subprocess.run([sys.executable, "-m", "udi.artifacts", "check"], env={**env, "UDI_S3_ENDPOINT": "http://x:9", "UDI_S3_ALLOW_INSECURE": "0"}, capture_output=True, text=True)
    assert cfg.returncode == 1 and "https" in cfg.stdout


# ---------------------------------------------------------------- through the real API and the real consumers
@pytest.fixture
def s3_api(ctx, moto_url, bucket):  # noqa: F811
    st = make(moto_url, bucket, prefix="udi")
    set_store_for_tests(st)
    ctx.s3 = st
    yield ctx
    set_store_for_tests(None)


def test_storage_endpoints_are_admin_only_and_never_show_credentials(s3_api):
    admin = login(s3_api)
    _, des = make_user(s3_api, admin, "dana@acme.com", "Designer")
    assert s3_api.client.get(f"{V1}/system/storage", headers=des).status_code == 403
    assert s3_api.client.post(f"{V1}/system/storage/check", headers=des).status_code == 403
    info = s3_api.client.get(f"{V1}/system/storage", headers=admin).json()
    assert info["backend"] == "s3" and info["prefix"] == "udi" and info["tls"] is False
    r = s3_api.client.post(f"{V1}/system/storage/check", headers=admin).json()
    assert r["ok"] is True and r["steps"][-1] == "delete ok"
    acts = [(a["action"], a["detail"].get("ok")) for a in s3_api.client.get(f"{V1}/audit?limit=20", headers=admin).json()["items"]]
    assert ("storage.check", True) in acts
    assert "secret" not in json.dumps(info).lower() and s3_api.client.get(f"{V1}/system/storage").status_code == 401


def test_execution_artifacts_are_listed_and_downloaded_from_the_object_store(s3_api):
    admin = login(s3_api)
    setup_flow(s3_api, admin)
    s3_api.client.post(f"{V1}/flows/emp/publish", headers=admin)
    s3_api.client.post(f"{V1}/flows/emp/versions/1/deployments", json={"environment": "DEV"}, headers=admin)
    run = s3_api.client.post(f"{V1}/executions", json={"flow": "emp", "environment": "DEV", "version": 1}, headers=admin).json()["id"]
    s3_api.s3.put(f"runs/{run}/t/result.json", b'{"status": "imported", "rows": 2}')
    s3_api.s3.put(f"runs/{run}/t/spool/00000001.json", b"{}")  # internal spool files are never listed
    items = s3_api.client.get(f"{V1}/executions/{run}/artifacts", headers=admin).json()["items"]
    assert [i["name"] if "name" in i else i["path"] for i in items] and all("spool" not in json.dumps(i) for i in items)
    name = next((i.get("name") or i["path"]).split(f"runs/{run}/")[-1] for i in items)
    d = s3_api.client.get(f"{V1}/executions/{run}/artifacts/{name}", headers=admin)
    assert d.status_code == 200 and d.content == b'{"status": "imported", "rows": 2}'
    _, op = make_user(s3_api, admin, "ops@acme.com", "Viewer")
    assert s3_api.client.get(f"{V1}/executions/{run}/artifacts/{name}", headers=op).status_code == 403  # business data: needs view_payload
    s3_api.s3.delete(f"runs/{run}/t/result.json")
    assert s3_api.client.get(f"{V1}/executions/{run}/artifacts/{name}", headers=admin).status_code == 404


def test_fusion_templates_and_load_results_work_unchanged_on_the_object_store(s3_api):
    from test_fusion import AP
    from udi.connectors.fusion import templates as ft
    assert ft.create_version("acme", AP) == {"kind": "fbdi", "code": "AP_INVOICES", "version": 1}
    assert ft.create_version("acme", AP)["version"] == 2  # immutable versions: a new one, never an edit
    assert ft.list_versions("acme", "fbdi", "AP_INVOICES") == [1, 2]
    assert ft.list_templates("acme") == [{"kind": "fbdi", "code": "AP_INVOICES", "versions": [1, 2]}]
    assert ft.get_template("acme", "fbdi", "AP_INVOICES", 2)["code"] == "AP_INVOICES"
    keys = [o["Key"] for o in boto3.client("s3", endpoint_url=s3_api.s3._c.meta.endpoint_url, region_name="us-east-1").list_objects_v2(Bucket=s3_api.s3.s.bucket)["Contents"]]
    assert sorted(keys) == ["udi/templates/acme/fbdi/AP_INVOICES/v1.json", "udi/templates/acme/fbdi/AP_INVOICES/v2.json"]  # really in the bucket, under the prefix


def test_local_store_refuses_a_symlinked_file_or_directory_that_points_outside(tmp_path):
    outside = tmp_path / "outside"; outside.mkdir(); (outside / "secret.txt").write_text("top secret")
    s = LocalArtifactStore(tmp_path / "root")
    try:
        os.symlink(outside / "secret.txt", s.root / "link.txt")
        os.symlink(outside, s.root / "linkdir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks needs a privilege this account does not have")
    for op in (lambda: s.get("link.txt"), lambda: s.put("link.txt", b"x"), lambda: s.get("linkdir/secret.txt"), lambda: s.put("linkdir/new.txt", b"x")):
        with pytest.raises(ArtifactError, match="escapes"):
            op()
    assert (outside / "secret.txt").read_text() == "top secret" and not (outside / "new.txt").exists()


# ---------------------------------------------------------------- streaming files (uploads of any size without holding them in memory)
def test_put_file_and_get_file_stream_large_files_and_verify_integrity(store, tmp_path):
    src = tmp_path / "big.bin"
    block = bytes(range(256)) * 4096  # 1 MiB
    with open(src, "wb") as f:
        for _ in range(20):  # 20 MiB: above boto3's 8 MiB multipart threshold
            f.write(block)
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    info = store.put_file("big/x.bin", str(src), digest)
    assert info.size == 20 << 20 and store.exists("big/x.bin")
    dest = tmp_path / "back.bin"
    store.get_file("big/x.bin", str(dest), verify_sha256=digest)
    assert dest.read_bytes() == src.read_bytes()
    with pytest.raises(ArtifactError, match="integrity"):
        store.get_file("big/x.bin", str(tmp_path / "bad.bin"), verify_sha256="0" * 64)  # a wrong expectation is refused
    with pytest.raises(ArtifactError, match="not found"):
        store.get_file("big/nope.bin", str(tmp_path / "none.bin"))


def test_a_stored_file_changed_behind_the_stores_back_is_detected_on_get_file(moto_url, bucket, tmp_path):
    s = make(moto_url, bucket)
    src = tmp_path / "a.csv"
    src.write_text("a,b\n1,2\n")
    s.put_file("f/a.csv", str(src))  # no digest supplied: computed while uploading and kept as metadata
    c = boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1")
    meta = c.head_object(Bucket=bucket, Key="f/a.csv")["Metadata"]
    c.put_object(Bucket=bucket, Key="f/a.csv", Body=b"a,b\n9,9\n", Metadata=meta)
    with pytest.raises(ArtifactError, match="integrity"):
        s.get_file("f/a.csv", str(tmp_path / "out.csv"))


def test_a_large_upload_goes_through_the_api_to_the_object_store_and_comes_back_identical(ctx, moto_url, bucket, tmp_path):  # noqa: F811
    st = make(moto_url, bucket, prefix="udi", sse="AES256")
    set_store_for_tests(st)
    try:
        admin = login(ctx)
        body = "id,name,note\n" + "".join(f"{i},name-{i},{'x' * 40}\n" for i in range(220000))  # ~12 MB
        r = ctx.client.post(f"{V1}/files", data={"environment": "DEV"}, files={"file": ("big.csv", body.encode(), "text/csv")}, headers=admin)
        assert r.status_code == 201, r.text
        f = r.json()
        assert f["size_bytes"] == len(body) and f["detected"]["row_count"] == 220000 and f["status"] == "READY"
        raw = boto3.client("s3", endpoint_url=moto_url, region_name="us-east-1")
        obj = raw.list_objects_v2(Bucket=bucket)["Contents"]
        assert len(obj) == 1 and obj[0]["Key"].startswith("udi/uploads/") and obj[0]["Key"].endswith(f"/{f['id']}/data") and "big" not in obj[0]["Key"]
        head = raw.head_object(Bucket=bucket, Key=obj[0]["Key"])
        assert head["ServerSideEncryption"] == "AES256" and head["Metadata"]["sha256"] == f["sha256"]
        d = ctx.client.get(f"{V1}/files/{f['id']}/download", headers=admin)
        assert d.status_code == 200 and d.content == body.encode()
        c = ctx.client.delete(f"{V1}/files/{f['id']}", headers=admin)
        assert c.status_code == 200 and raw.list_objects_v2(Bucket=bucket).get("KeyCount", 0) == 0  # the object is really gone from the bucket
    finally:
        set_store_for_tests(None)

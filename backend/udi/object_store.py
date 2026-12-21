"""S3-compatible object-store backend for the artifact store (AWS S3, MinIO, Oracle OCI / Ceph / Wasabi S3-compatible APIs).

Implements the same `ArtifactStore` protocol as `LocalArtifactStore`, so Fusion files/results/templates, spooled chunks and the
artifact download API work unchanged on shared object storage and any worker on any node can resume any run.

Design points (decisions #66-68):
  * Same path rules as the local store: every key goes through `clean_path`, so a caller can never address outside the configured
    bucket prefix ('..', absolute paths, odd characters are refused before any request is made).
  * An S3 PUT is atomic: a reader sees the old object or the whole new one. Every object is stored with a SHA-256 (sent as an
    S3 checksum so the SERVICE verifies the upload, and kept in metadata so every read verifies the download): corruption or
    tampering is an `ArtifactError`, never silently returned data.
  * TLS is required for the endpoint unless explicitly allowed for local development; encryption at rest is requested with
    SSE (AES256 or aws:kms) when configured; credentials come from the standard credential chain or explicit environment
    variables, are never part of any message, log line or repr, and are not stored in the database or in flows.
  * Every failure becomes `ArtifactError` with a short, credential-free message; transient errors are retried by the client
    (bounded attempts, bounded timeouts) so a stalled store cannot hang a worker forever.
Limits (documented, not hidden): artifacts are handled as bytes in memory (the protocol is bytes-in / bytes-out), a single PUT is limited by
the service (5 GB on AWS), and S3-compatible products without strong read-after-write consistency may show a just-written object late."""
from __future__ import annotations

import base64
import hashlib
import os
import time
from dataclasses import dataclass
from typing import Any

from udi.artifacts import ArtifactError, ArtifactInfo, clean_path

try:  # the S3 client is optional: only the s3 backend needs it
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:  # pragma: no cover - exercised only where boto3 is absent
    boto3 = None  # type: ignore[assignment]


@dataclass(frozen=True)
class S3Settings:
    bucket: str
    prefix: str = ""
    endpoint_url: str | None = None  # None = AWS
    region: str = "us-east-1"
    path_style: bool = False  # MinIO and most S3-compatible products need path-style addressing
    sse: str | None = None  # None | "AES256" | "aws:kms"
    kms_key_id: str | None = None
    allow_insecure: bool = False  # plain http endpoints: local development only
    connect_timeout: float = 5.0
    read_timeout: float = 30.0
    max_attempts: int = 4

    def __post_init__(self) -> None:
        if not self.bucket or not self.bucket.replace("-", "").replace(".", "").isalnum() or len(self.bucket) < 3 or len(self.bucket) > 63:
            raise ValueError("S3 bucket name is missing or invalid")
        if self.sse not in (None, "AES256", "aws:kms"):
            raise ValueError("UDI_S3_SSE must be AES256 or aws:kms")
        if self.kms_key_id and self.sse != "aws:kms":
            raise ValueError("a KMS key id needs UDI_S3_SSE=aws:kms")
        if self.endpoint_url and not self.endpoint_url.lower().startswith("https://") and not self.allow_insecure:
            raise ValueError("the object-store endpoint must use https (set UDI_S3_ALLOW_INSECURE=1 for local development only)")
        if self.endpoint_url and not self.endpoint_url.lower().startswith(("http://", "https://")):
            raise ValueError("the object-store endpoint must be an http(s) URL")
        if self.prefix:
            try:
                clean_path(self.prefix)  # same rules as artifact paths
            except ArtifactError as e:
                raise ValueError("UDI_S3_PREFIX contains characters or segments that are not allowed") from e

    @staticmethod
    def from_env(env=os.environ) -> "S3Settings":
        g = env.get
        return S3Settings(bucket=g("UDI_S3_BUCKET", ""), prefix=g("UDI_S3_PREFIX", "").strip("/"), endpoint_url=g("UDI_S3_ENDPOINT") or None,
                          region=g("UDI_S3_REGION", "us-east-1"), path_style=g("UDI_S3_PATH_STYLE", "0") == "1", sse=g("UDI_S3_SSE") or None,
                          kms_key_id=g("UDI_S3_KMS_KEY_ID") or None, allow_insecure=g("UDI_S3_ALLOW_INSECURE", "0") == "1",
                          connect_timeout=float(g("UDI_S3_CONNECT_TIMEOUT", "5")), read_timeout=float(g("UDI_S3_READ_TIMEOUT", "30")),
                          max_attempts=int(g("UDI_S3_MAX_ATTEMPTS", "4")))


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class S3ArtifactStore:
    PAGE = 1000  # keys per list request (the service maximum); a smaller value is used by tests to exercise paging cheaply

    def __init__(self, settings: S3Settings, *, client: Any = None, access_key: str | None = None, secret_key: str | None = None,
                 session_token: str | None = None):
        if boto3 is None and client is None:
            raise ArtifactError("the S3 artifact backend needs the 'boto3' package (pip install boto3)")
        self.s = settings
        self._prefix = (settings.prefix.strip("/") + "/") if settings.prefix else ""
        cfg = Config(region_name=settings.region, connect_timeout=settings.connect_timeout, read_timeout=settings.read_timeout,
                     retries={"max_attempts": settings.max_attempts, "mode": "standard"}, s3={"addressing_style": "path" if settings.path_style else "auto"})
        kw: dict[str, Any] = {}
        if access_key and secret_key:  # otherwise the standard chain: env vars, shared config, instance/pod role
            kw.update(aws_access_key_id=access_key, aws_secret_access_key=secret_key, aws_session_token=session_token)
        self._c = client or boto3.client("s3", endpoint_url=settings.endpoint_url, config=cfg, **kw)

    def __repr__(self) -> str:  # never anything credential-like
        return f"S3ArtifactStore(bucket={self.s.bucket!r}, prefix={self.s.prefix!r}, endpoint={self.s.endpoint_url!r})"

    # -- helpers -------------------------------------------------------------------------------------------
    def _key(self, path: str) -> str:
        return self._prefix + clean_path(path)

    def _fail(self, what: str, path: str, e: Exception) -> ArtifactError:
        code = ""
        if isinstance(e, ClientError):
            code = str(e.response.get("Error", {}).get("Code", ""))
        return ArtifactError(f"object store {what} failed for '{path}'" + (f" ({code})" if code else f" ({type(e).__name__})"))

    # -- protocol -------------------------------------------------------------------------------------------
    def put(self, path: str, data: bytes) -> ArtifactInfo:
        key, digest = self._key(path), _sha(data)
        extra: dict[str, Any] = {"Metadata": {"sha256": digest}, "ChecksumSHA256": base64.b64encode(bytes.fromhex(digest)).decode()}
        if self.s.sse:
            extra["ServerSideEncryption"] = self.s.sse
            if self.s.kms_key_id:
                extra["SSEKMSKeyId"] = self.s.kms_key_id
        try:
            self._c.put_object(Bucket=self.s.bucket, Key=key, Body=data, **extra)
        except (ClientError, BotoCoreError) as e:
            raise self._fail("write", path, e) from e
        return ArtifactInfo(clean_path(path), len(data), time.time())

    def get(self, path: str) -> bytes:
        key = self._key(path)
        try:
            r = self._c.get_object(Bucket=self.s.bucket, Key=key)
            data = r["Body"].read()
        except ClientError as e:
            if str(e.response.get("Error", {}).get("Code", "")) in ("NoSuchKey", "404", "NotFound"):
                raise ArtifactError(f"artifact not found: {path}") from e
            raise self._fail("read", path, e) from e
        except BotoCoreError as e:
            raise self._fail("read", path, e) from e
        want = (r.get("Metadata") or {}).get("sha256")
        if want and _sha(data) != want:  # corruption or tampering between write and read
            raise ArtifactError(f"artifact failed its integrity check: {path}")
        if r.get("ContentLength") is not None and r["ContentLength"] != len(data):
            raise ArtifactError(f"artifact was truncated in transit: {path}")
        return data

    def put_file(self, path: str, src: str, sha256: str | None = None) -> ArtifactInfo:
        """Upload a file from disk with boto3's managed (multipart, parallel) transfer: never the whole file in memory."""
        key = self._key(path)
        digest = sha256
        if not digest:
            h = hashlib.sha256()
            with open(src, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            digest = h.hexdigest()
        extra: dict[str, Any] = {"Metadata": {"sha256": digest}}
        if self.s.sse:
            extra["ServerSideEncryption"] = self.s.sse
            if self.s.kms_key_id:
                extra["SSEKMSKeyId"] = self.s.kms_key_id
        try:
            self._c.upload_file(src, self.s.bucket, key, ExtraArgs=extra)
        except (ClientError, BotoCoreError, OSError) as e:
            raise self._fail("write", path, e) from e
        return ArtifactInfo(clean_path(path), os.path.getsize(src), time.time())

    def get_file(self, path: str, dest: str, verify_sha256: str | None = None) -> None:
        """Download to `dest` (managed, streaming) and verify the SHA-256 recorded at upload (or the one supplied)."""
        key = self._key(path)
        try:
            head = self._c.head_object(Bucket=self.s.bucket, Key=key)
            self._c.download_file(self.s.bucket, key, dest)
        except ClientError as e:
            if str(e.response.get("Error", {}).get("Code", "")) in ("NoSuchKey", "404", "NotFound"):
                raise ArtifactError(f"artifact not found: {path}") from e
            raise self._fail("read", path, e) from e
        except (BotoCoreError, OSError) as e:
            raise self._fail("read", path, e) from e
        want = verify_sha256 or (head.get("Metadata") or {}).get("sha256")
        if want:
            h = hashlib.sha256()
            with open(dest, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            if h.hexdigest() != want:
                raise ArtifactError(f"artifact failed its integrity check: {path}")

    def exists(self, path: str) -> bool:
        try:
            self._c.head_object(Bucket=self.s.bucket, Key=self._key(path))
            return True
        except ClientError as e:
            if str(e.response.get("Error", {}).get("Code", "")) in ("404", "NoSuchKey", "NotFound"):
                return False
            raise self._fail("lookup", path, e) from e
        except BotoCoreError as e:
            raise self._fail("lookup", path, e) from e

    def delete(self, path: str) -> None:
        try:
            self._c.delete_object(Bucket=self.s.bucket, Key=self._key(path))  # S3 deletes are idempotent
        except (ClientError, BotoCoreError) as e:
            raise self._fail("delete", path, e) from e

    def list(self, prefix: str) -> list[ArtifactInfo]:
        p = self._prefix + (clean_path(prefix) + "/" if prefix else "")  # trailing slash: 'runs/1' must not match 'runs/10'
        out: list[ArtifactInfo] = []
        token = None
        try:
            while True:
                kw: dict[str, Any] = {"Bucket": self.s.bucket, "Prefix": p, "MaxKeys": self.PAGE, **({"ContinuationToken": token} if token else {})}
                r = self._c.list_objects_v2(**kw)
                for o in r.get("Contents", []):
                    rel = o["Key"][len(self._prefix):]
                    if rel.endswith("/"):  # "folder" placeholder objects some consoles create
                        continue
                    out.append(ArtifactInfo(rel, int(o["Size"]), o["LastModified"].timestamp()))
                if not r.get("IsTruncated"):
                    break
                token = r.get("NextContinuationToken")
        except (ClientError, BotoCoreError) as e:
            raise self._fail("list", prefix or "/", e) from e
        return sorted(out, key=lambda a: a.path)

    def delete_prefix(self, prefix: str) -> None:
        keys = [self._prefix + a.path for a in self.list(prefix)]
        try:
            for i in range(0, len(keys), 1000):  # the API deletes at most 1000 keys per call
                self._c.delete_objects(Bucket=self.s.bucket, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]], "Quiet": True})
        except (ClientError, BotoCoreError) as e:
            raise self._fail("delete", prefix, e) from e

    # -- operations ---------------------------------------------------------------------------------------------
    def check(self) -> dict:
        """Connectivity and permission probe used by the admin status endpoint and the CLI: write, read back, delete one small object."""
        t0 = time.time()
        probe = f"_udi_probe/{int(t0 * 1000)}-{os.getpid()}.txt"
        steps: list[str] = []
        try:
            self._c.head_bucket(Bucket=self.s.bucket)
            steps.append("bucket reachable")
            self.put(probe, b"udi-probe")
            steps.append("write ok")
            ok = self.get(probe) == b"udi-probe"
            steps.append("read-back ok" if ok else "read-back MISMATCH")
            self.delete(probe)
            steps.append("delete ok")
            return {"ok": ok, "steps": steps, "latency_ms": int((time.time() - t0) * 1000)}
        except ClientError as e:
            return {"ok": False, "steps": steps, "error": f"{e.response.get('Error', {}).get('Code', 'error')}", "latency_ms": int((time.time() - t0) * 1000)}
        except (ArtifactError, BotoCoreError) as e:
            return {"ok": False, "steps": steps, "error": str(e)[:200], "latency_ms": int((time.time() - t0) * 1000)}

    def describe(self) -> dict:
        from urllib.parse import urlparse
        host = urlparse(self.s.endpoint_url).netloc if self.s.endpoint_url else "AWS S3"
        return {"backend": "s3", "bucket": self.s.bucket, "prefix": self.s.prefix, "endpoint": host, "region": self.s.region,
                "encryption": self.s.sse or "none requested", "tls": bool(not self.s.endpoint_url or self.s.endpoint_url.lower().startswith("https://"))}

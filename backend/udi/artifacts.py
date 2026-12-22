"""Artifact store: durable, shared storage for spooled chunks, generated files and job results.

LocalArtifactStore keeps files under a directory (UDI_ARTIFACT_DIR). For multi-node deployments that directory MUST be a
shared volume so any worker can resume another worker's run; an object-store adapter (S3/Azure/OCI) implements the same
protocol later. Paths are relative, validated (no '..', no absolute paths, no drive letters) and writes are atomic
(temp file + rename), so a reader never sees a half-written artifact."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

_SAFE = re.compile(r"^[A-Za-z0-9_.@\-]+$")


class ArtifactError(Exception):
    pass


@dataclass
class ArtifactInfo:
    path: str
    size: int
    modified: float


class ArtifactStore(Protocol):
    def put(self, path: str, data: bytes) -> ArtifactInfo: ...
    def get(self, path: str) -> bytes: ...
    def exists(self, path: str) -> bool: ...
    def delete(self, path: str) -> None: ...
    def list(self, prefix: str) -> list[ArtifactInfo]: ...


def clean_path(path: str) -> str:
    if str(path).replace("\\", "/").startswith("/"):  # absolute: refuse, do not silently reinterpret as relative
        raise ArtifactError(f"invalid artifact path '{path}'")
    parts = [p for p in str(path).replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") or not _SAFE.match(p) for p in parts):
        raise ArtifactError(f"invalid artifact path '{path}'")
    return "/".join(parts)


def _long_path_root(p: Path) -> Path:
    """Windows refuses paths over 260 characters unless they carry the extended-length prefix (\\\\?\\) or the machine enables long paths (it is off by
    default). Artifact keys are long (organisation/environment/file ids, three UUIDs, then a temp-file name) and the store often sits in a deep folder, so an
    upload fails with "file not found" for the sake of a single character. Every path is built from the root, so prefixing the root covers them all."""
    if os.name != "nt":
        return p
    s = str(p)
    if s.startswith("\\\\?\\"):
        return p
    return Path("\\\\?\\UNC\\" + s[2:]) if s.startswith("\\\\") else Path("\\\\?\\" + s)


class LocalArtifactStore:
    def __init__(self, root: str | os.PathLike):
        self.root = _long_path_root(Path(root).resolve())
        self.root.mkdir(parents=True, exist_ok=True)

    def _p(self, path: str) -> Path:
        """Absolute path inside the root. The PARENT directory is resolved (so a symlinked directory cannot lead outside) and a symlinked
        final component is refused; the file itself is never resolved, because resolving a file another writer is replacing at that
        instant can transiently give a different answer on Windows."""
        target = self.root / clean_path(path)
        parent = target.parent.resolve()
        if parent != self.root and self.root not in parent.parents:
            raise ArtifactError("path escapes the artifact root")
        p = parent / target.name
        if p.is_symlink():
            raise ArtifactError("path escapes the artifact root")
        return p

    @staticmethod
    def _replace(tmp: str, dst: Path) -> None:
        """os.replace, tolerant of Windows: replacing a file that another writer is replacing at that instant raises PermissionError
        (POSIX never does). Two writers of the same artifact are legitimate (a retried worker), so retry briefly; the last writer wins."""
        for attempt in range(40):
            try:
                os.replace(tmp, dst)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 39:
                    raise
                time.sleep(0.005 * (attempt + 1))

    def put(self, path: str, data: bytes) -> ArtifactInfo:
        p = self._p(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            self._replace(tmp, p)  # atomic: readers see the old file or the whole new one
        except OSError as e:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise ArtifactError(f"artifact could not be written: {path} ({type(e).__name__})") from e
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return ArtifactInfo(clean_path(path), len(data), p.stat().st_mtime)

    def get(self, path: str) -> bytes:
        p = self._p(path)
        if not p.is_file():  # missing, or a directory: both are simply "no such artifact"
            raise ArtifactError(f"artifact not found: {path}")
        try:
            return p.read_bytes()
        except OSError as e:
            raise ArtifactError(f"artifact not readable: {path}") from e

    def exists(self, path: str) -> bool:
        return self._p(path).is_file()

    def delete(self, path: str) -> None:
        try:
            self._p(path).unlink()
        except FileNotFoundError:
            pass

    def list(self, prefix: str) -> list[ArtifactInfo]:
        base = self._p(prefix)
        if not base.is_dir():
            return []
        out = []
        for f in sorted(base.rglob("*")):
            if f.is_file() and not f.name.startswith(".tmp-"):
                out.append(ArtifactInfo(f.relative_to(self.root).as_posix(), f.stat().st_size, f.stat().st_mtime))
        return out

    def put_file(self, path: str, src: str, sha256: str | None = None) -> ArtifactInfo:
        """Store a file from disk WITHOUT loading it into memory (uploads of any size). Atomic like put()."""
        import shutil
        p = self._p(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".tmp-")
        os.close(fd)
        try:
            shutil.copyfile(src, tmp)
            self._replace(tmp, p)
        except OSError as e:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise ArtifactError(f"artifact could not be written: {path} ({type(e).__name__})") from e
        return ArtifactInfo(clean_path(path), p.stat().st_size, p.stat().st_mtime)

    def get_file(self, path: str, dest: str, verify_sha256: str | None = None) -> None:
        """Copy an artifact to `dest` without loading it into memory; optionally verify its SHA-256 while copying."""
        p = self._p(path)
        if not p.is_file():
            raise ArtifactError(f"artifact not found: {path}")
        h = hashlib.sha256()
        try:
            with open(p, "rb") as f, open(dest, "wb") as out:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
                    out.write(block)
        except OSError as e:
            raise ArtifactError(f"artifact not readable: {path}") from e
        if verify_sha256 and h.hexdigest() != verify_sha256:
            raise ArtifactError(f"artifact failed its integrity check: {path}")

    def describe(self) -> dict:
        return {"backend": "local", "directory": str(self.root).removeprefix("\\\\?\\"), "encryption": "none (protect the directory with disk encryption and permissions)",
                "shared_volume_required_for_multiple_nodes": True}

    def check(self) -> dict:
        """Same probe as the object store: write, read back, delete one small file."""
        import time
        t0 = time.time()
        probe = f"_udi_probe/{int(t0 * 1000)}-{os.getpid()}.txt"
        steps: list[str] = []
        try:
            self.put(probe, b"udi-probe"); steps.append("write ok")
            ok = self.get(probe) == b"udi-probe"; steps.append("read-back ok" if ok else "read-back MISMATCH")
            self.delete(probe); steps.append("delete ok")
            return {"ok": ok, "steps": steps, "latency_ms": int((time.time() - t0) * 1000)}
        except (ArtifactError, OSError) as e:
            return {"ok": False, "steps": steps, "error": str(e)[:200], "latency_ms": int((time.time() - t0) * 1000)}

    def delete_prefix(self, prefix: str) -> None:
        import shutil
        base = self._p(prefix)
        if base.is_dir():
            shutil.rmtree(base, ignore_errors=True)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_override: ArtifactStore | None = None
_default: ArtifactStore | None = None


def get_store() -> ArtifactStore:
    global _default
    if _override is not None:
        return _override
    if _default is None:
        _default = build_store(os.environ)
    return _default


def build_store(env=os.environ) -> ArtifactStore:
    """UDI_ARTIFACT_BACKEND=local (default; UDI_ARTIFACT_DIR) or s3 (UDI_S3_* settings, see udi/object_store.py)."""
    backend = env.get("UDI_ARTIFACT_BACKEND", "local").lower()
    if backend == "local":
        return LocalArtifactStore(env.get("UDI_ARTIFACT_DIR", "artifacts"))
    if backend == "s3":
        from udi.object_store import S3ArtifactStore, S3Settings
        try:
            st = S3Settings.from_env(env)
        except ValueError as e:
            raise ArtifactError(f"invalid object-store configuration: {e}") from e
        return S3ArtifactStore(st, access_key=env.get("UDI_S3_ACCESS_KEY_ID"), secret_key=env.get("UDI_S3_SECRET_ACCESS_KEY"),
                               session_token=env.get("UDI_S3_SESSION_TOKEN"))
    raise ArtifactError(f"unknown UDI_ARTIFACT_BACKEND '{backend}' (use local or s3)")


def set_store_for_tests(s: ArtifactStore | None) -> None:
    global _override
    _override = s


if __name__ == "__main__":  # python -m udi.artifacts check : verify the configured backend end to end (exit 0 = healthy)
    import json
    import sys
    if sys.argv[1:] != ["check"]:
        sys.exit("usage: python -m udi.artifacts check")
    try:
        st = build_store()
        res = {**getattr(st, "describe", lambda: {})(), **getattr(st, "check", lambda: {"ok": False, "error": "no probe available"})()}
    except ArtifactError as e:
        res = {"ok": False, "error": str(e)}
    print(json.dumps(res, indent=2))
    sys.exit(0 if res.get("ok") else 1)

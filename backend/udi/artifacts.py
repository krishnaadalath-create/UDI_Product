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


class LocalArtifactStore:
    def __init__(self, root: str | os.PathLike):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _p(self, path: str) -> Path:
        p = (self.root / clean_path(path)).resolve()
        if self.root not in p.parents:
            raise ArtifactError("path escapes the artifact root")
        return p

    def put(self, path: str, data: bytes) -> ArtifactInfo:
        p = self._p(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)  # atomic: readers see the old file or the whole new one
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
        _default = LocalArtifactStore(os.environ.get("UDI_ARTIFACT_DIR", "artifacts"))
    return _default


def set_store_for_tests(s: ArtifactStore | None) -> None:
    global _override
    _override = s

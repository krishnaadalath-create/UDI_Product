"""Managed-file lifecycle: ingest an upload, re-detect with the user's overrides, read, expire, delete. Database + artifact store; no HTTP here."""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from udi.artifacts import ArtifactError, ArtifactStore
from udi.files import detect as D
from udi.files import scan as S
from udi.files import validate as V
from udi.platform import models as m

SORTS = {"uploaded_at": m.ManagedFile.uploaded_at, "name": m.ManagedFile.name, "size": m.ManagedFile.size_bytes, "status": m.ManagedFile.status}
OVERRIDE_KEYS = ("encoding", "delimiter", "has_header", "sheet", "record_path", "null_tokens", "file_type")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class FileSettings:
    max_bytes: int = 200 << 20
    retention_default_days: int = 90
    retention_max_days: int = 3650
    scanner: S.Scanner = field(default_factory=S.NoScanner)
    scan_required: bool = False

    @staticmethod
    def from_env(env=os.environ) -> "FileSettings":
        return FileSettings(max_bytes=int(float(env.get("UDI_UPLOAD_MAX_MB", "200")) * (1 << 20)), retention_default_days=int(env.get("UDI_UPLOAD_RETENTION_DAYS", "90")),
                            retention_max_days=int(env.get("UDI_UPLOAD_RETENTION_MAX_DAYS", "3650")), scanner=S.scanner_from_env(env),
                            scan_required=env.get("UDI_SCAN_REQUIRED", "0") == "1")

    def public(self) -> dict:
        return {"max_mb": round(self.max_bytes / (1 << 20), 1), "allowed_extensions": sorted(V.EXT), "retention_default_days": self.retention_default_days,
                "retention_max_days": self.retention_max_days, "scanner": self.scanner.name, "scan_required": self.scan_required}


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def tmp_dir() -> str:
    return tempfile.mkdtemp(prefix="udi-files-", dir=os.environ.get("UDI_TMP_DIR") or None)


def object_key(org_id: str, env_id: str, file_id: str) -> str:
    return f"uploads/{org_id}/{env_id}/{file_id}/data"  # generated from ids only: the client's file name never reaches a path


def effective_options(f: m.ManagedFile) -> dict:
    """What the readers need: the detection result (which already reflects the user's overrides) plus the stored override keys."""
    d = dict(f.detected or {})
    return {"file_type": d.get("file_type") or f.file_type, "encoding": d.get("encoding"), "delimiter": d.get("delimiter"), "has_header": d.get("has_header"),
            "sheet": d.get("sheet"), "record_path": d.get("record_path"), "null_tokens": d.get("null_tokens"), "columns": d.get("columns") or []}


def _status(det: D.Detection, scan_status: str) -> str:
    if scan_status == "QUARANTINED":
        return "QUARANTINED"
    return "NEEDS_REVIEW" if det.problems else "READY"


def ingest(db: Session, store: ArtifactStore, *, org_id: str, env: m.Environment, user_id: str, tmp_path: str, display_name: str, description: str = "",
           retention_days: int | None = None, options: dict | None = None, settings: FileSettings) -> m.ManagedFile:
    """Validate -> hash -> detect -> scan -> store -> record. Raises V.FileRejected (nothing stored) for anything that must not be accepted."""
    name = V.clean_name(display_name)
    size = os.path.getsize(tmp_path)
    ft = V.validate_upload(tmp_path, name, size, settings.max_bytes)
    ov = {k: v for k, v in (options or {}).items() if k in OVERRIDE_KEYS and v is not None}
    try:
        det = D.detect(tmp_path, ft, ov)
    except D.DetectError as e:
        raise V.FileRejected(e.code, e.message) from e
    except Exception as e:  # noqa: BLE001 - a hostile or corrupt file must never become a 500
        raise V.FileRejected("BAD_CONTENT", f"the file could not be read as {ft} ({type(e).__name__})") from e
    result = settings.scanner.scan(tmp_path)
    file_status, scan_label = S.decide(result, settings.scan_required)
    if result.status == "infected":
        raise V.FileRejected("MALWARE", result.detail or "malware detected")  # infected files are refused outright: nothing is stored
    days = settings.retention_default_days if retention_days is None else int(retention_days)
    if not 1 <= days <= settings.retention_max_days:
        raise V.FileRejected("BAD_RETENTION", f"retention must be between 1 and {settings.retention_max_days} days")
    fid = str(uuid.uuid4())
    digest = sha256_file(tmp_path)
    key = object_key(org_id, env.id, fid)
    store.put_file(key, tmp_path, digest)  # streams; never the whole file in memory
    now = utcnow()
    row = m.ManagedFile(id=fid, org_id=org_id, environment_id=env.id, name=name, description=description.strip()[:1000], object_key=key, file_type=ft, size_bytes=size,
                        sha256=digest, uploaded_by=user_id, uploaded_at=now, status=_status(det, "QUARANTINED" if file_status == "QUARANTINED" else ""),
                        scan_status=scan_label, scan_detail=result.detail[:300], detected=det.as_dict(), options=ov, retention_days=days, expires_at=now + timedelta(days=days))
    try:
        db.add(row)
        db.flush()
    except Exception:
        with contextlib.suppress(ArtifactError):
            store.delete(key)  # do not leave an orphan object behind
        raise
    return row


@contextlib.contextmanager
def local_copy(store: ArtifactStore, f: m.ManagedFile) -> Iterator[str]:
    """A verified temporary copy of the stored bytes (integrity checked against the recorded SHA-256), removed afterwards."""
    d = tmp_dir()
    p = os.path.join(d, "data")
    try:
        store.get_file(f.object_key, p, verify_sha256=f.sha256)
        yield p
    finally:
        shutil.rmtree(d, ignore_errors=True)


def redetect(db: Session, store: ArtifactStore, f: m.ManagedFile, options: dict) -> m.ManagedFile:
    """Apply the user's overrides (delimiter, encoding, header, sheet, record path, null tokens) and detect again from the stored bytes."""
    ov = {k: v for k, v in {**(f.options or {}), **options}.items() if k in OVERRIDE_KEYS and v is not None}
    with local_copy(store, f) as p:
        try:
            det = D.detect(p, f.file_type, ov)
        except D.DetectError as e:
            raise V.FileRejected(e.code, e.message) from e
    f.detected, f.options = det.as_dict(), ov
    if f.status in ("READY", "NEEDS_REVIEW"):
        f.status = "NEEDS_REVIEW" if det.problems else "READY"
    return f


def rescan(db: Session, store: ArtifactStore, f: m.ManagedFile, settings: FileSettings) -> m.ManagedFile:
    with local_copy(store, f) as p:
        res = settings.scanner.scan(p)
    status, label = S.decide(res, settings.scan_required)
    f.scan_status, f.scan_detail = label, res.detail[:300]
    if res.status == "infected":
        store.delete(f.object_key)
        f.status, f.deleted_at = "DELETED", utcnow()
    elif status == "READY" and f.status == "QUARANTINED":
        f.status = "NEEDS_REVIEW" if (f.detected or {}).get("problems") else "READY"
    elif status == "QUARANTINED":
        f.status = "QUARANTINED"
    return f


def delete(db: Session, store: ArtifactStore, f: m.ManagedFile, status: str = "DELETED") -> None:
    if f.status in ("DELETED", "EXPIRED"):
        return
    store.delete(f.object_key)
    f.status, f.deleted_at = status, utcnow()


def purge_expired(db: Session, store: ArtifactStore, now: datetime | None = None) -> list[str]:
    """Retention: remove the bytes of files past their expiry. The metadata row stays (status EXPIRED) so history and audit remain meaningful."""
    now = now or utcnow()
    done = []
    for f in db.scalars(select(m.ManagedFile).where(m.ManagedFile.expires_at.is_not(None), m.ManagedFile.expires_at <= now, m.ManagedFile.status.in_(("READY", "NEEDS_REVIEW", "QUARANTINED")))):
        try:
            delete(db, store, f, "EXPIRED")
            done.append(f.id)
        except ArtifactError:
            continue  # try again next time
    db.flush()
    return done


def resolve(db: Session, org_id: str, env_id: str, ref: str) -> m.ManagedFile | None:
    """`#<id>` is an exact file; anything else is a name and means the most recent upload with that name in this environment (including ones that need review/quarantined, so the caller can explain)."""
    q = select(m.ManagedFile).where(m.ManagedFile.org_id == org_id, m.ManagedFile.environment_id == env_id, m.ManagedFile.status.in_(("READY", "NEEDS_REVIEW", "QUARANTINED")))
    if ref.startswith("#"):
        return db.scalar(q.where(m.ManagedFile.id == ref[1:]))
    return db.scalar(q.where(m.ManagedFile.name == ref).order_by(m.ManagedFile.uploaded_at.desc()))

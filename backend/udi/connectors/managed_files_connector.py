"""Read-only connector over files uploaded to UDI (Files page / POST /files).

Connection: type `managed_files`, no settings. Object: a file NAME (the most recent usable upload with that name in the environment) or `#<file id>`
for an exact file. The read is restartable and DETERMINISTIC: the cursor carries the id of the file being read, so a resumed run continues in the
very same file even if a newer upload with the same name has arrived since. Files that need review (e.g. duplicate headers) or are quarantined are
refused with an explanation, never read."""
from __future__ import annotations

from typing import Iterator, Optional

from udi.artifacts import ArtifactError, get_store
from udi.files import catalog, readers
from udi.files import detect as D
from udi.files import service as svc
from udi.platform import models as m
from udi.sdk import Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema, RecordBatch


class ManagedFilesConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        s = config.settings
        self.org_id, self.env_id = s.get("_org_id", ""), s.get("_env_id", "")

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="managed_files", can_read=True, can_write=False, schema_discovery=True, pagination=True, bulk=True,
                            secure_agent_compatible=False)  # the files live in UDI: an agent cannot reach them

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        return []

    def test_connection(self) -> None:
        if catalog.engine() is None:
            raise ConnectorError("managed files are not available in this process", "UNAVAILABLE")
        if not self.env_id:
            raise ConnectorError("managed files need an environment", "INVALID_CONFIG")

    # ------------------------------------------------------------------ lookup
    def _file(self, ref: str, fid: str | None = None) -> dict:
        try:
            with catalog.session() as db:
                f = db.get(m.ManagedFile, fid) if fid else svc.resolve(db, self.org_id, self.env_id, ref)
                if f and (f.org_id != self.org_id or f.environment_id != self.env_id):
                    f = None
                if not f or f.status in ("DELETED", "EXPIRED"):
                    raise ConnectorError(f"no usable uploaded file named '{ref}' in this environment" + (" (the file read so far was deleted or has expired)" if fid else ""), "NOT_FOUND")
                if f.status == "QUARANTINED":
                    raise ConnectorError(f"the file '{f.name}' is quarantined ({f.scan_detail or f.scan_status}) and cannot be used", "FILE_QUARANTINED")
                if f.status == "NEEDS_REVIEW":
                    raise ConnectorError(f"the file '{f.name}' needs attention before it can be used: " + "; ".join((f.detected or {}).get("problems", []))[:300]
                                         + ". Fix the reading options on the Files page.", "FILE_NEEDS_REVIEW")
                return {"id": f.id, "name": f.name, "object_key": f.object_key, "sha256": f.sha256, "opts": svc.effective_options(f), "file_type": f.file_type}
        except RuntimeError as e:
            raise ConnectorError(str(e), "UNAVAILABLE") from e

    def discover_schema(self, object_name: str, options: dict | None = None) -> ObjectSchema:
        f = self._file(object_name)
        return ObjectSchema(name=f["name"], fields=[FieldSchema(name=c["name"], type=c["type"], nullable=c.get("nullable", True)) for c in f["opts"]["columns"]])

    def read(self, object_name: str, *, batch_size: int, cursor: Optional[str] = None, options: dict | None = None) -> Iterator[RecordBatch]:
        fid, skip = None, 0
        if cursor:  # "<file id>:<rows already delivered>": resume the SAME file
            try:
                fid, n = cursor.rsplit(":", 1)
                skip = int(n)
            except ValueError as e:
                raise ConnectorError("invalid cursor", "INVALID_CURSOR") from e
        f = self._file(object_name, fid)
        try:
            with svc.local_copy(get_store(), _Shim(f)) as path:
                pos, buf = 0, []
                for row in readers.iter_rows(path, f["opts"]):
                    pos += 1
                    if pos <= skip:
                        continue
                    buf.append(row)
                    if len(buf) >= batch_size:
                        yield RecordBatch(records=buf, next_cursor=f"{f['id']}:{pos}")
                        buf = []
                if buf:
                    yield RecordBatch(records=buf)
        except ArtifactError as e:
            raise ConnectorError(str(e), "STORAGE_ERROR", True) from e
        except D.DetectError as e:
            raise ConnectorError(e.message, e.code) from e


class _Shim:
    """local_copy() needs only these two attributes of a file row."""
    def __init__(self, f: dict):
        self.object_key, self.sha256 = f["object_key"], f["sha256"]

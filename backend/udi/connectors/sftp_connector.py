"""SFTP connector (paramiko).

Security
  * The server's host key MUST be pinned (`host_key_sha256` = the "SHA256:..." fingerprint, or `host_key` = the public
    key line). There is no trust-on-first-use and no way to disable verification.
  * The address connected to is the one the egress policy validated (resolved once; no DNS-rebinding window).
  * Remote paths are confined to `base_dir` (lexically and via the server's realpath, so a symlink cannot escape).
  * Secrets (password, private_key, passphrase) come from the secrets store, never from the flow; they are never logged.

Connection settings: host, port (22), username, base_dir, host_key_sha256 | host_key, timeout_seconds, max_bytes
  (whole-file formats), secrets: password | private_key [+ passphrase]
Source options: format (csv|tsv|jsonl|json|xlsx; default from extension), delimiter, encoding, sheet, add_filename_column;
  the object may contain * and ? to read several files in name order.
Target options: columns, mode (overwrite|append), delimiter, atomic (default true: write <name>.part, rename when the
  target is complete), cleanup_ledger (default true)

Delivery: writes use the same BEGIN/DONE ledger as the CSV connector (offset-based rollback of a crashed write), so a
confirmed-but-unrecorded chunk is never written twice. SFTP has no fsync guarantee: durability is the server's."""
from __future__ import annotations

import base64
import csv
import fnmatch
import hashlib
import io
import json
import posixpath
import shutil
import socket
import tempfile
from typing import Iterator, Optional

import paramiko

from udi.connectors.files_common import infer
from udi.connectors.json_connector import _flat
from udi.sdk import (Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema, RecordBatch,
                     WriteResult)
from udi.sdk.egress import EgressDenied, get_policy

FORMATS = {".csv": "csv", ".tsv": "tsv", ".jsonl": "jsonl", ".ndjson": "jsonl", ".json": "json", ".xlsx": "xlsx", ".xml": "xml"}


def fingerprint(key: paramiko.PKey) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")


def _prefetch(f) -> None:
    """Read-ahead is an optimisation only: a server that refuses FSTAT must still be readable."""
    try:
        f.prefetch()
    except (IOError, OSError):
        pass


def _load_key(pem: str, passphrase: Optional[str]) -> paramiko.PKey:
    last: Exception | None = None
    for cls in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
        try:
            return cls.from_private_key(io.StringIO(pem), password=passphrase)
        except paramiko.PasswordRequiredException as e:
            raise ConnectorError("the private key is encrypted: a passphrase is required", "AUTH_FAILED") from e
        except (paramiko.SSHException, ValueError) as e:
            last = e
    raise ConnectorError("the private key could not be read (unsupported type, wrong passphrase, or malformed)", "AUTH_FAILED") from last


class SftpConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        s = self.s = dict(config.settings)
        self.host, self.port = str(s.get("host", "")).strip(), int(s.get("port", 22) or 22)
        self.base = posixpath.normpath("/" + str(s.get("base_dir", "/")).strip().lstrip("/")) if s.get("base_dir") else "/"
        self.timeout = float(s.get("timeout_seconds") or 30)
        self.max_bytes = int(float(s.get("max_bytes") or 100_000_000))
        self._t: paramiko.Transport | None = None
        self._sftp: paramiko.SFTPClient | None = None

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="sftp", can_read=True, can_write=True, schema_discovery=True, pagination=True, bulk=True,
                            idempotency=True, auth_methods=["password", "private_key"], secure_agent_compatible=True)

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        s, probs = config.settings, []
        if not s.get("host"):
            probs.append("host is required")
        if not s.get("username"):
            probs.append("username is required")
        if not (s.get("host_key_sha256") or s.get("host_key")):
            probs.append("a pinned host key is required: set host_key_sha256 (SHA256:...) or host_key; trust-on-first-use is not supported")
        elif s.get("host_key_sha256") and not str(s["host_key_sha256"]).startswith("SHA256:"):
            probs.append("host_key_sha256 must look like SHA256:AbCd... (as printed by ssh-keygen -lf)")
        if not (s.get("password") or s.get("private_key")):
            probs.append("a password or a private_key is required")
        try:
            if not 1 <= int(s.get("port", 22) or 22) <= 65535:
                raise ValueError
        except (TypeError, ValueError):
            probs.append("port must be 1-65535")
        return probs

    # ------------------------------------------------------------------ connection
    def _connect(self) -> paramiko.SFTPClient:
        if self._sftp:
            return self._sftp
        s = self.s
        try:
            ips = get_policy().resolve(self.host, self.port)
        except EgressDenied as e:
            raise ConnectorError(f"destination not allowed: {e}", "EGRESS_DENIED") from e
        sock, last = None, None
        for ip in ips:  # only validated addresses, in order
            try:
                sock = socket.create_connection((ip, self.port), timeout=self.timeout)
                break
            except OSError as e:
                last = e
        if sock is None:
            raise ConnectorError(f"cannot connect to {self.host}:{self.port}: {type(last).__name__}", "NETWORK", True)
        t = paramiko.Transport(sock)
        try:
            t.banner_timeout = self.timeout
            t.start_client(timeout=self.timeout)
            self._verify_host_key(t.get_remote_server_key())
            if s.get("private_key"):
                t.auth_publickey(s["username"], _load_key(s["private_key"], s.get("passphrase")))
            else:
                t.auth_password(s["username"], s["password"])
        except ConnectorError:
            t.close()
            raise
        except paramiko.AuthenticationException as e:
            t.close()
            raise ConnectorError("authentication failed", "AUTH_FAILED") from e
        except (paramiko.SSHException, EOFError, OSError, socket.timeout) as e:
            t.close()
            raise ConnectorError(f"SSH negotiation failed: {type(e).__name__}", "NETWORK", True) from e
        sftp = paramiko.SFTPClient.from_transport(t)
        sftp.get_channel().settimeout(self.timeout)
        self._t, self._sftp = t, sftp
        return sftp

    def _verify_host_key(self, key: paramiko.PKey) -> None:
        s = self.s
        got = fingerprint(key)
        if s.get("host_key_sha256"):
            ok = s["host_key_sha256"].strip() == got
        elif s.get("host_key"):
            parts = str(s["host_key"]).split()
            ok = len(parts) >= 2 and parts[0] == key.get_name() and parts[1] == key.get_base64()
        else:
            raise ConnectorError("no pinned host key configured", "INVALID_CONFIG")
        if not ok:
            raise ConnectorError(f"HOST KEY MISMATCH for {self.host}: the server presented {got}, which is not the pinned key. "
                                 "Do not continue unless the administrator confirms the server key changed.", "HOST_KEY_MISMATCH")

    def close(self) -> None:
        for c in (self._sftp, self._t):
            try:
                if c:
                    c.close()
            except Exception:  # noqa: BLE001
                pass
        self._sftp = self._t = None

    def test_connection(self) -> None:
        sftp = self._connect()
        try:
            sftp.listdir(self.base)
        except (IOError, OSError) as e:
            raise ConnectorError(f"base_dir '{self.base}' is not accessible: {e}", "NOT_FOUND") from e

    # ------------------------------------------------------------------ paths
    def _path(self, name: str, *, must_exist_dir: bool = False) -> str:
        n = str(name).strip()
        if not n or "\x00" in n:
            raise ConnectorError("empty or invalid path", "INVALID_CONFIG")
        full = posixpath.normpath(n if n.startswith("/") else posixpath.join(self.base, n))
        if full != self.base and not full.startswith(self.base.rstrip("/") + "/"):
            raise ConnectorError("path escapes base_dir", "FORBIDDEN")
        return full

    def _confined(self, sftp: paramiko.SFTPClient, full: str) -> None:
        """A symlink inside base_dir must not lead outside it: compare the server's resolved path."""
        try:
            real = sftp.normalize(full)
            base_real = sftp.normalize(self.base)
        except (IOError, OSError):
            return  # does not exist (yet): nothing to resolve
        if real != base_real and not real.startswith(base_real.rstrip("/") + "/"):
            raise ConnectorError("path resolves outside base_dir (symbolic link?)", "FORBIDDEN")

    def _files(self, sftp: paramiko.SFTPClient, pattern: str) -> list[str]:
        full = self._path(pattern)
        if not any(ch in posixpath.basename(full) for ch in "*?["):
            self._confined(sftp, full)
            try:
                sftp.stat(full)
            except (IOError, OSError) as e:
                raise ConnectorError(f"file not found: {pattern}", "NOT_FOUND") from e
            return [full]
        d = posixpath.dirname(full)
        try:
            names = sorted(n for n in sftp.listdir(d) if fnmatch.fnmatch(n, posixpath.basename(full)))
        except (IOError, OSError) as e:
            raise ConnectorError(f"directory not found: {posixpath.dirname(pattern) or '/'}", "NOT_FOUND") from e
        files = [posixpath.join(d, n) for n in names]
        for f in files:
            self._confined(sftp, f)
        if not files:
            raise ConnectorError(f"no files match '{pattern}'", "NOT_FOUND")
        return files

    # ------------------------------------------------------------------ read
    def _rows(self, sftp: paramiko.SFTPClient, path: str, o: dict) -> Iterator[dict]:
        fmt = o.get("format") or FORMATS.get(posixpath.splitext(path)[1].lower())
        if fmt not in ("csv", "tsv", "jsonl", "json", "xlsx", "xml"):
            raise ConnectorError(f"cannot determine the format of '{posixpath.basename(path)}'; set options.format", "INVALID_CONFIG")
        tag = posixpath.basename(path) if o.get("add_filename_column") else None
        enc = o.get("encoding", "utf-8-sig")
        if fmt in ("csv", "tsv"):
            with sftp.open(path, "rb") as f:
                _prefetch(f)
                r = csv.DictReader(io.TextIOWrapper(f, encoding=enc, newline=""), delimiter=o.get("delimiter", "\t" if fmt == "tsv" else ","))
                if r.fieldnames is None:
                    return
                if len(set(r.fieldnames)) != len(r.fieldnames):
                    raise ConnectorError("duplicate headers", "DUPLICATE_HEADER")
                for row in r:
                    yield ({**row, "_source_file": tag} if tag else dict(row))
        elif fmt == "jsonl":
            with sftp.open(path, "rb") as f:
                _prefetch(f)
                for i, line in enumerate(io.TextIOWrapper(f, encoding=enc), 1):
                    if line.strip():
                        try:
                            rec = _flat(json.loads(line))
                        except json.JSONDecodeError as e:
                            raise ConnectorError(f"{posixpath.basename(path)} line {i}: {e.msg}", "BAD_JSON") from e
                        yield ({**rec, "_source_file": tag} if tag else rec)
        else:  # whole-file formats are size-capped and handled locally in a private temp dir
            if sftp.stat(path).st_size > self.max_bytes:
                raise ConnectorError(f"{posixpath.basename(path)} is larger than max_bytes ({self.max_bytes:,})", "TOO_LARGE")
            tmp = tempfile.mkdtemp(prefix="udi-sftp-")
            try:
                local = f"{tmp}/data{posixpath.splitext(path)[1]}"
                sftp.get(path, local)
                if fmt == "json":
                    with open(local, encoding=enc) as fh:
                        data = json.load(fh)
                    if not isinstance(data, list):
                        raise ConnectorError("top-level JSON must be an array of objects", "BAD_SHAPE")
                    for d in data:
                        rec = _flat(d)
                        yield ({**rec, "_source_file": tag} if tag else rec)
                elif fmt == "xml":  # same parser (and the same XXE / entity-bomb refusal) as the XML connector and uploads
                    from udi.files import detect as D
                    try:
                        det = D.detect_xml(local, {"record_path": o.get("record")} if o.get("record") else {})
                        cols = [c["name"] for c in det.columns]
                        for rec in D.iter_xml_records(local, det.record_path):
                            full = {**{c: None for c in cols}, **rec}
                            yield ({**full, "_source_file": tag} if tag else full)
                    except D.DetectError as e:
                        raise ConnectorError(e.message, e.code) from e
                else:
                    from udi.connectors.excel_connector import ExcelConnector
                    ex = ExcelConnector(ConnectionConfig(connector_type="excel", settings={"base_dir": tmp}))
                    g = ex._rows("data.xlsx", {"sheet": o.get("sheet")} if o.get("sheet") else None)
                    next(g)
                    for rec in g:
                        yield ({**rec, "_source_file": tag} if tag else rec)
            except json.JSONDecodeError as e:
                raise ConnectorError(f"invalid JSON: {e.msg}", "BAD_JSON") from e
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    def read(self, object_name, *, batch_size, cursor=None, options=None) -> Iterator[RecordBatch]:
        o = options or {}
        sftp = self._connect()
        files = self._files(sftp, object_name)
        skip, pos, buf = int(cursor or 0), 0, []
        try:
            for path in files:
                for rec in self._rows(sftp, path, o):
                    pos += 1
                    if pos <= skip:
                        continue
                    buf.append(rec)
                    if len(buf) >= batch_size:
                        yield RecordBatch(records=buf, next_cursor=str(pos))
                        buf = []
        except (IOError, OSError, EOFError, paramiko.SSHException, socket.timeout) as e:
            if isinstance(e, ConnectorError):
                raise
            raise ConnectorError(f"read failed: {type(e).__name__}", "NETWORK", True) from e
        if buf:
            yield RecordBatch(records=buf)

    def discover_schema(self, object_name, options=None) -> ObjectSchema:
        rows: list[dict] = []
        for b in self.read(object_name, batch_size=200, options=options):
            rows = b.records
            break
        if not rows:
            raise ConnectorError("no records found to infer a schema from", "EMPTY")
        cols: list[str] = []
        for r in rows:
            cols += [c for c in r if c not in cols]
        return ObjectSchema(name=object_name, fields=[FieldSchema(name=c, type=infer([r.get(c) for r in rows])) for c in cols])

    # ------------------------------------------------------------------ write (ledger protocol, as the CSV connector)
    def _data_path(self, object_name: str, o: dict) -> tuple[str, str, str]:
        final = self._path(object_name)
        data = final + ".part" if o.get("atomic", True) else final
        return final, data, final + ".udi-ledger"

    def _ledger_state(self, sftp, ledger: str, key: str) -> tuple[Optional[str], Optional[int], Optional[str]]:
        """(state, offset, data_path). The BEGIN record names the file being written, so recovery never has to guess."""
        state, offset, dpath = None, None, None
        try:
            with sftp.open(ledger, "rb") as f:
                text = f.read().decode("utf-8", errors="replace")
        except (IOError, OSError):
            return None, None, None
        for line in text.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[1] == key:
                state = parts[0]
                if state == "BEGIN":
                    offset = int(parts[2]) if len(parts) > 2 else None
                    dpath = parts[3] if len(parts) > 3 else None
        return state, offset, dpath

    def _append(self, sftp, path: str, data: bytes) -> None:
        with sftp.open(path, "ab") as f:
            f.write(data)
            f.flush()

    def reconcile(self, object_name, idempotency_key) -> Optional[bool]:
        sftp = self._connect()
        final = self._path(object_name)
        ledger = final + ".udi-ledger"
        state, offset, dpath = self._ledger_state(sftp, ledger, idempotency_key)
        if state == "DONE":
            return True
        if state == "BEGIN":  # a write started and never completed: roll the file back to its pre-write size
            data = self._path(dpath) if dpath else final + ".part"
            try:
                sftp.truncate(data, offset or 0)
            except (IOError, OSError) as e:
                raise ConnectorError(f"cannot roll back a partial write: {e}", "WRITE_FAILED", True) from e
            self._append(sftp, ledger, f"ABORT\t{idempotency_key}\n".encode())
        return False

    def prepare_write(self, object_name: str) -> None:
        sftp = self._connect()
        d = posixpath.dirname(self._path(object_name))
        try:
            sftp.stat(d)
        except (IOError, OSError) as e:
            raise ConnectorError(f"target directory does not exist: {d}", "NOT_FOUND") from e
        self._confined(sftp, d)

    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        o = options or {}
        sftp = self._connect()
        final, data, ledger = self._data_path(object_name, o)
        state, _, _ = self._ledger_state(sftp, ledger, idempotency_key)
        if state == "DONE":
            return WriteResult(written=0, skipped_duplicate=True)
        if state == "BEGIN":
            self.reconcile(object_name, idempotency_key)
        columns = o.get("columns")
        try:
            size = sftp.stat(data).st_size
        except (IOError, OSError):
            size = 0
        if not columns:
            if size:
                with sftp.open(data, "rb") as f:
                    columns = next(csv.reader(io.TextIOWrapper(f, encoding="utf-8", newline="")))
            else:
                columns = list(records[0].keys()) if records else []
        is_new = size == 0 or (o.get("mode", "overwrite") == "overwrite" and bool(o.get("first_chunk")))
        offset = 0 if is_new else size
        buf = io.StringIO(newline="")
        w = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore", delimiter=o.get("delimiter", ","), lineterminator="\n")
        if is_new:
            w.writeheader()
        for rec in records:
            w.writerow({c: ("" if rec.get(c) is None else rec.get(c)) for c in columns})
        payload = buf.getvalue().encode("utf-8")
        try:
            self._append(sftp, ledger, f"BEGIN\t{idempotency_key}\t{offset}\t{data}\n".encode())
            if is_new:
                with sftp.open(data, "wb") as f:
                    f.write(payload)
                    f.flush()
            else:
                self._append(sftp, data, payload)
            self._append(sftp, ledger, f"DONE\t{idempotency_key}\n".encode())
        except (IOError, OSError, EOFError, paramiko.SSHException, socket.timeout) as e:
            try:  # best effort immediate rollback; if the link is dead, the next attempt's reconcile() does it
                self.close()
                self.reconcile(object_name, idempotency_key)
            except Exception:  # noqa: BLE001
                pass
            raise ConnectorError(f"write failed: {type(e).__name__}", "NETWORK", True) from e
        return WriteResult(written=len(records))

    def finalize_write(self, object_name, *, options=None) -> None:
        o = options or {}
        sftp = self._connect()
        final, data, ledger = self._data_path(object_name, o)
        if o.get("atomic", True):
            try:
                sftp.stat(data)
                part = True
            except (IOError, OSError):
                part = False
            if part:
                try:
                    sftp.posix_rename(data, final)  # atomic replace (OpenSSH extension)
                except (IOError, OSError):
                    try:
                        sftp.remove(final)
                    except (IOError, OSError):
                        pass
                    sftp.rename(data, final)  # fallback: not atomic on servers without posix-rename
            else:
                try:
                    sftp.stat(final)  # already published by an earlier attempt
                except (IOError, OSError):
                    cols = o.get("columns") or []  # nothing was written (empty result): publish an empty file with the header
                    with sftp.open(final, "wb") as f:
                        f.write((",".join(cols) + "\n").encode() if cols else b"")
        if o.get("cleanup_ledger", True):
            try:
                sftp.remove(ledger)
            except (IOError, OSError):
                pass

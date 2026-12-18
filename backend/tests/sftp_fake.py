"""A real SFTP server (paramiko server API) rooted in a temp directory. Password + public-key auth, fault injection."""
import io
import os
import socket
import threading

import paramiko
from paramiko import SFTPAttributes, SFTPHandle, SFTPServer, SFTPServerInterface
from paramiko.sftp import SFTP_FAILURE, SFTP_OK


class _Auth(paramiko.ServerInterface):
    def __init__(self, fake):
        self.fake = fake

    def get_allowed_auths(self, username):
        return "password,publickey"

    def check_auth_password(self, username, password):
        self.fake.auth_attempts.append(("password", username))
        return paramiko.AUTH_SUCCESSFUL if self.fake.users.get(username) == password else paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        self.fake.auth_attempts.append(("key", username))
        ok = any(key == k for k in self.fake.authorized_keys.get(username, []))
        return paramiko.AUTH_SUCCESSFUL if ok else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class _Handle(SFTPHandle):
    def __init__(self, flags, fake):
        super().__init__(flags)
        self.fake = fake

    def stat(self):
        try:
            return SFTPAttributes.from_stat(os.fstat((self.readfile or self.writefile).fileno()))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def write(self, offset, data):
        self.fake.writes += 1
        if self.fake.fail_write_after is not None and self.fake.writes > self.fake.fail_write_after:
            return SFTP_FAILURE
        if self.fake.fail_data_writes and not str(self.filename).endswith(".udi-ledger"):
            self.fake.failed_data_writes += 1
            return SFTP_FAILURE  # data writes fail, ledger writes still work: a half-done chunk
        return super().write(offset, data)


class _Fs(SFTPServerInterface):
    def __init__(self, server, *a, **k):
        super().__init__(server, *a, **k)
        self.fake = _Fs.fake

    def _real(self, path):
        rel = os.path.normpath(path.lstrip("/"))
        return os.path.join(self.fake.root, "" if rel == "." else rel)

    def list_folder(self, path):
        try:
            out = []
            for n in os.listdir(self._real(path)):
                a = SFTPAttributes.from_stat(os.stat(os.path.join(self._real(path), n)))
                a.filename = n
                out.append(a)
            return out
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def stat(self, path):
        try:
            return SFTPAttributes.from_stat(os.stat(self._real(path)))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    lstat = stat

    def open(self, path, flags, attr):
        real = self._real(path)
        try:
            binary_flag = getattr(os, "O_BINARY", 0)
            fd = os.open(real, flags | binary_flag, 0o666)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        h = _Handle(flags, self.fake)
        h.filename = real
        if flags & os.O_WRONLY:
            mode = "ab" if flags & os.O_APPEND else "wb"
        elif flags & os.O_RDWR:
            mode = "a+b" if flags & os.O_APPEND else "r+b"
        else:
            mode = "rb"
        f = os.fdopen(fd, mode)
        h.readfile = h.writefile = f
        return h

    def remove(self, path):
        try:
            os.remove(self._real(path)); return SFTP_OK
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def rename(self, old, new):
        try:
            if os.path.exists(self._real(new)):
                return SFTP_FAILURE  # plain SFTP rename refuses to overwrite
            os.rename(self._real(old), self._real(new)); return SFTP_OK
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def posix_rename(self, old, new):
        try:
            os.replace(self._real(old), self._real(new)); self.fake.posix_renames += 1; return SFTP_OK
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def mkdir(self, path, attr):
        try:
            os.mkdir(self._real(path)); return SFTP_OK
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def chattr(self, path, attr):
        try:
            if attr.st_size is not None:
                with open(self._real(path), "r+b") as f:
                    f.truncate(attr.st_size)
            return SFTP_OK
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    def canonicalize(self, path):
        norm = "/" + os.path.normpath(path.lstrip("/")).replace(os.sep, "/").lstrip("./")
        if norm in self.fake.links:  # simulated symlink: realpath reveals where it really points
            return self.fake.links[norm]
        real = os.path.realpath(self._real(path))
        root = os.path.realpath(self.fake.root)
        rel = os.path.relpath(real, root) if real.startswith(root) else None
        if rel is None:
            return "/" + os.path.basename(real)  # points outside the root: report something outside any base_dir we use
        return "/" + ("" if rel == "." else rel.replace(os.sep, "/"))


class FakeSftp:
    def __init__(self, root, users=None):
        self.root = str(root)
        self.users = users if users is not None else {"svc": "pw-123"}
        self.authorized_keys: dict[str, list] = {}
        self.host_key = paramiko.ECDSAKey.generate(bits=256)
        self.auth_attempts: list = []
        self.writes = 0
        self.fail_write_after = None
        self.fail_data_writes = False
        self.links: dict[str, str] = {}
        self.failed_data_writes = 0
        self.posix_renames = 0
        self.sock = socket.socket(); self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0)); self.sock.listen(10)
        self.port = self.sock.getsockname()[1]
        self.stop = False
        _Fs.fake = self
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def fingerprint(self):
        from udi.connectors.sftp_connector import fingerprint
        return fingerprint(self.host_key)

    @property
    def host_key_line(self):
        return f"{self.host_key.get_name()} {self.host_key.get_base64()}"

    def _accept(self):
        while not self.stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        t = paramiko.Transport(conn)
        t.add_server_key(self.host_key)
        t.set_subsystem_handler("sftp", SFTPServer, _Fs)
        try:
            t.start_server(server=_Auth(self))
            while t.is_active():
                t.join(0.2)
        except Exception:  # noqa: BLE001
            pass

    def close(self):
        self.stop = True
        self.sock.close()


def pem(key) -> str:
    b = io.StringIO()
    key.write_private_key(b)
    return b.getvalue()

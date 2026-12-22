"""The agent's LOCAL policy. This is the control that must hold even if the control plane is compromised or wrong:
the agent only runs instructions that pass it, whatever the control plane asks.

  allowed_types  connector types the agent may run (empty => none)
  allowed_hosts  destinations it may reach: "host", "host:port", ".suffix", "*.suffix", "10.0.0.0/8", "10.0.0.0/8:443"
                 (empty => no network destination at all)
  allowed_dirs   directories file connectors may use (empty => none)
Every URL-like setting value, and the type-specific destination fields, are checked. Hostnames are resolved by the agent and
every resolved address must be acceptable; cloud-metadata/link-local/multicast addresses are never allowed (EgressPolicy)."""
from __future__ import annotations

import ipaddress
import os
import re
import socket
from dataclasses import dataclass, field
from urllib.parse import urlsplit


from udi.sdk.egress import EgressDenied, EgressPolicy

_URLISH = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
FILE_TYPES = {"csv", "json", "excel", "xml"}


class PolicyDenied(Exception):
    pass


@dataclass
class AgentPolicy:
    allowed_types: set[str] = field(default_factory=set)
    allowed_hosts: list[str] = field(default_factory=list)
    allowed_dirs: list[str] = field(default_factory=list)
    require_https: bool = True
    allow_loopback: bool = False  # dev/test only

    def egress_policy(self) -> EgressPolicy:
        """Connectors on the agent run under this: private ranges ARE allowed (that is the point of an agent), metadata never."""
        return EgressPolicy(allow_private=True, allow_loopback=self.allow_loopback, require_https=self.require_https)

    # ------------------------------------------------------------------ destinations
    @staticmethod
    def destinations(ctype: str, s: dict) -> tuple[list[tuple[str, int]], list[str]]:
        hosts: list[tuple[str, int]] = []
        dirs: list[str] = []

        def url(u: str) -> None:
            p = urlsplit(u)
            if not p.hostname:
                raise PolicyDenied(f"cannot determine the destination host of '{u[:60]}'")
            hosts.append((p.hostname.lower(), p.port or (443 if p.scheme in ("https", "wss") else 80)))
        if ctype in ("rest", "fusion", "ebs") and s.get("base_url"):
            url(str(s["base_url"]))
        elif ctype == "soap" and s.get("endpoint_url"):
            url(str(s["endpoint_url"]))
        elif ctype == "sftp":
            if not s.get("host"):
                raise PolicyDenied("an sftp connection needs a host")
            hosts.append((str(s["host"]).lower(), int(s.get("port") or 22)))
        elif ctype == "database":
            from udi.connectors.database import spec as dbspec
            from udi.sdk import ConnectorError
            try:
                sp = dbspec.build(s)
            except ConnectorError as e:
                raise PolicyDenied(f"the database connection settings are not valid: {e}") from e
            if sp.unresolved and not sp.endpoints and not sp.files:
                raise PolicyDenied(f"cannot determine the database destination ({sp.unresolved}); give a host (or a file) the agent can check")
            hosts += [(h.lower(), p) for h, p in sp.endpoints]
            dirs += [os.path.dirname(os.path.abspath(f)) for f in sp.files]
        elif ctype in FILE_TYPES:
            dirs.append(str(s.get("base_dir", "")))
        # anything else that looks like a URL is a destination too (token_url, wsdl_url, ...)
        handled = {"base_url", "endpoint_url"} | ({"url", "jdbc_url", "odbc_connection_string", "tns_descriptor"} if ctype == "database" else set())  # judged above
        for k, v in s.items():
            if k not in handled and isinstance(v, str) and _URLISH.match(v):
                url(v)
        if s.get("ca_bundle"):
            dirs.append(str(s["ca_bundle"]))
        return hosts, dirs

    # ------------------------------------------------------------------ checks
    def check(self, ctype: str, settings: dict) -> None:
        if ctype not in self.allowed_types:
            raise PolicyDenied(f"connector type '{ctype}' is not allowed on this agent")
        hosts, dirs = self.destinations(ctype, settings)
        for h, port in hosts:
            self._check_host(h, port)
        for d in dirs:
            self._check_dir(d)

    def _check_dir(self, d: str) -> None:
        if not d or not self.allowed_dirs:
            raise PolicyDenied("file access is not allowed on this agent (no allowed directories)" if not self.allowed_dirs else "a directory is required")
        real = os.path.realpath(d)
        for a in self.allowed_dirs:
            base = os.path.realpath(a)
            try:
                if os.path.commonpath([os.path.normcase(real), os.path.normcase(base)]) == os.path.normcase(base):
                    return
            except ValueError:  # different drives
                continue
        raise PolicyDenied("the directory is outside this agent's allowed directories")

    def _check_host(self, host: str, port: int) -> None:
        if not self.allowed_hosts:
            raise PolicyDenied("network access is not allowed on this agent (no allowed hosts)")
        try:  # all resolved addresses are judged: one bad record poisons the name
            ips = self.egress_policy().resolve(host, port or 443)
        except EgressDenied as e:
            raise PolicyDenied(str(e)) from e
        rules = []
        for rule in self.allowed_hosts:
            r, rport = self._split(rule)
            if rport and port and rport != port:
                continue
            rules.append(r)
        if any(self._name_matches(r, host) for r in rules):
            return  # the NAME was approved (its addresses already passed the egress policy above)
        nets = [n for n in (self._net(r) for r in rules) if n is not None]
        if nets and all(any(ipaddress.ip_address(i.split("%")[0]) in n for n in nets) for i in ips):
            return  # every resolved address is covered by SOME approved range
        raise PolicyDenied(f"destination {host}{f':{port}' if port else ''} is not on this agent's allowlist")

    @staticmethod
    def _split(rule: str) -> tuple[str, int | None]:
        rule = rule.strip().lower()
        if rule.count(":") == 1 and rule.rsplit(":", 1)[1].isdigit():
            return rule.rsplit(":", 1)[0], int(rule.rsplit(":", 1)[1])
        return rule, None

    @staticmethod
    def _net(rule: str):
        try:
            return ipaddress.ip_network(rule, strict=False)
        except ValueError:
            return None

    @staticmethod
    def _name_matches(rule: str, host: str) -> bool:
        if AgentPolicy._net(rule) is not None:
            return False
        host = host.rstrip(".")
        if rule.startswith("*."):
            return host.endswith(rule[1:])
        if rule.startswith("."):
            return host.endswith(rule) or host == rule[1:]
        return host == rule.rstrip(".")

    @classmethod
    def from_config(cls, c: dict) -> "AgentPolicy":
        return cls(allowed_types=set(c.get("allowed_types", [])), allowed_hosts=list(c.get("allowed_hosts", [])),
                   allowed_dirs=list(c.get("allowed_dirs", [])), require_https=bool(c.get("require_https", True)),
                   allow_loopback=bool(c.get("allow_loopback", False)))


_NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,100}$")


class SecretMissing(Exception):
    pass


class LocalSecrets:
    """Credentials live ONLY here. Sources: a JSON file {name: value} and env vars UDI_AGENT_SECRET_<NAME>."""

    def __init__(self, file: str | None = None, environ: dict | None = None):
        import json
        self._file = {}
        if file and os.path.exists(file):
            with open(file, encoding="utf-8") as f:
                self._file = {str(k): str(v) for k, v in json.load(f).items()}
        self._env = environ if environ is not None else os.environ

    def get(self, name: str) -> str:
        if not _NAME.match(str(name)):
            raise SecretMissing(f"invalid secret reference '{str(name)[:40]}'")
        if name in self._file:
            return self._file[name]
        v = self._env.get("UDI_AGENT_SECRET_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper())
        if v is None:
            raise SecretMissing(f"secret '{name}' is not defined on this agent")
        return v

    def resolve(self, refs: dict[str, str]) -> dict[str, str]:
        return {setting: self.get(ref) for setting, ref in (refs or {}).items()}

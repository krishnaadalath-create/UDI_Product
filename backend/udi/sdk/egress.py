"""Outbound-connection policy for connectors (SSRF defence). Connectors reach systems named by users, so every
outbound connection passes through here.

  ALWAYS denied: loopback*, link-local (incl. the 169.254.169.254 cloud-metadata endpoint), multicast, unspecified,
                 reserved, and well-known metadata hostnames.   (*unless allow_loopback, a dev/test switch)
  Denied by default: private ranges (RFC1918, ULA, CGNAT). On-premises estates enable `allow_private`; when an
                 allowlist is configured, ONLY listed hosts (exact or `.suffix`) may be contacted at all.
  Plain http denied by default (`require_https`).

The policy is process-level configuration (environment), never connection settings: a connection author must not be
able to loosen it. Resolution is done ONCE and the validated address is what gets connected to (see pinned_*), so a
hostile DNS server cannot answer differently between the check and the connection (DNS rebinding)."""
from __future__ import annotations

import contextlib
import contextvars
import ipaddress
import os
import socket
from dataclasses import dataclass, field

METADATA_HOSTS = {"metadata.google.internal", "metadata", "instance-data", "metadata.azure.com"}
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


class EgressDenied(Exception):
    pass


@dataclass(frozen=True)
class EgressPolicy:
    allow_private: bool = False
    allow_loopback: bool = False
    require_https: bool = True
    allowed_hosts: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_env(cls) -> "EgressPolicy":
        def flag(n: str) -> bool:
            return os.environ.get(n) == "1"
        hosts = tuple(h.strip().lower() for h in os.environ.get("UDI_CONNECTOR_ALLOWED_HOSTS", "").split(",") if h.strip())
        return cls(allow_private=flag("UDI_ALLOW_PRIVATE_CONNECTORS"), allow_loopback=flag("UDI_ALLOW_LOOPBACK_CONNECTORS"),
                   require_https=not flag("UDI_ALLOW_HTTP_CONNECTORS"), allowed_hosts=hosts)

    def _host_allowed(self, host: str) -> bool:
        if not self.allowed_hosts:
            return True
        h = host.lower().rstrip(".")
        return any(h == a or (a.startswith(".") and h.endswith(a)) or (a.startswith("*.") and h.endswith(a[1:])) for a in self.allowed_hosts)

    def _addr_denied(self, ip: str) -> str | None:
        a = ipaddress.ip_address(ip.split("%")[0])
        if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
            a = a.ipv4_mapped
        if a.is_loopback:
            return None if self.allow_loopback else "loopback addresses are not allowed"
        if a.is_link_local or a.is_multicast or a.is_unspecified or a.is_reserved:
            return "link-local, multicast and reserved addresses (including the cloud metadata endpoint) are never allowed"
        if a.is_private or (isinstance(a, ipaddress.IPv4Address) and a in _CGNAT):
            return None if self.allow_private else "private network addresses are not allowed (an administrator can enable them for on-premises systems)"
        return None

    def resolve(self, host: str, port: int) -> list[str]:
        """Return the validated addresses for host. Raises EgressDenied. Connect to the RETURNED address."""
        if not host:
            raise EgressDenied("no host")
        if host.lower().rstrip(".") in METADATA_HOSTS:
            raise EgressDenied("cloud metadata hosts are never allowed")
        if not self._host_allowed(host):
            raise EgressDenied(f"host '{host}' is not on the connector allowlist")
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            raise EgressDenied(f"cannot resolve host '{host}'") from e
        ips = list(dict.fromkeys(i[4][0] for i in infos))
        if not ips:
            raise EgressDenied(f"cannot resolve host '{host}'")
        for ip in ips:  # ALL answers must be acceptable: one bad record poisons the name
            why = self._addr_denied(ip)
            if why:
                raise EgressDenied(f"'{host}' resolves to a forbidden address: {why}")
        return ips

    def check_scheme(self, scheme: str) -> None:
        if scheme == "https" or (scheme == "http" and not self.require_https):
            return
        raise EgressDenied("only https is allowed" if scheme == "http" else f"scheme '{scheme}' is not allowed")


_override: EgressPolicy | None = None
_ctx: "contextvars.ContextVar[EgressPolicy | None]" = contextvars.ContextVar("udi_egress_policy", default=None)


def get_policy() -> EgressPolicy:
    """Context-scoped policy (the Secure Agent runs each instruction under its OWN policy), else the process policy."""
    return _ctx.get() or _override or EgressPolicy.from_env()


@contextlib.contextmanager
def policy_context(p: EgressPolicy):
    tok = _ctx.set(p)
    try:
        yield
    finally:
        _ctx.reset(tok)


def set_policy_for_tests(p: EgressPolicy | None) -> None:
    global _override
    _override = p

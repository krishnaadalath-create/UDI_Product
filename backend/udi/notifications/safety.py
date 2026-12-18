"""Safety for outbound notifications: SSRF guard, secret redaction, recipient validation."""
from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlsplit


class UnsafeDestination(ValueError):
    pass


def _addr_ok(ip: str) -> bool:
    a = ipaddress.ip_address(ip.split("%")[0])
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return not (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast or a.is_reserved
                or a.is_unspecified or (isinstance(a, ipaddress.IPv4Address) and a in ipaddress.ip_network("100.64.0.0/10")))


def check_host(host: str, port: int, allow_private: bool = False) -> None:
    """Every address the name resolves to must be public (blocks loopback, RFC1918, link-local incl. the
    169.254.169.254 metadata endpoint, CGNAT, multicast, IPv4-mapped IPv6, decimal/hex IP tricks)."""
    if not host:
        raise UnsafeDestination("destination has no host")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise UnsafeDestination(f"cannot resolve host '{host}'") from e
    if not infos:
        raise UnsafeDestination(f"cannot resolve host '{host}'")
    if not allow_private:
        for info in infos:
            if not _addr_ok(info[4][0]):
                raise UnsafeDestination("destination resolves to a private or internal address, which is not allowed")


def check_url(url: str, allow_private: bool = False, allow_http: bool = False) -> str:
    """Validate a webhook/Teams URL and return it. Called at save time AND again immediately before sending."""
    u = urlsplit(url.strip())
    if u.scheme != "https" and not (allow_http and u.scheme == "http"):
        raise UnsafeDestination("URL must use https")
    if u.username or u.password:
        raise UnsafeDestination("credentials inside the URL are not allowed; use the signing secret instead")
    if not u.hostname:
        raise UnsafeDestination("URL has no host")
    try:
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError as e:
        raise UnsafeDestination("invalid port") from e
    check_host(u.hostname, port, allow_private)
    return url.strip()


_EMAIL = re.compile(r"^[^@\s,;<>]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def check_recipients(addrs: list[str], max_n: int = 20) -> list[str]:
    if not addrs:
        raise UnsafeDestination("at least one recipient is required")
    if len(addrs) > max_n:
        raise UnsafeDestination(f"at most {max_n} recipients per channel")
    bad = [a for a in addrs if not _EMAIL.match(a) or "\n" in a or "\r" in a]
    if bad:
        raise UnsafeDestination(f"invalid email address: {bad[0]}")
    return [a.strip() for a in addrs]


_PATTERNS = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|authorization|private[_-]?key)\b(\s*[=:]\s*)([^\s,;&]+)"), r"\1\2***"),
    (re.compile(r"(?i)(https?://)[^\s/@:]+:[^\s/@]+@"), r"\1***:***@"),
    (re.compile(r"\b[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{10,}\b"), "***jwt***"),
]


def redact(text: str | None, limit: int = 300) -> str:
    """Strip credential-looking fragments and truncate. Notification text is metadata only, never row data."""
    t = text or ""
    for pat, rep in _PATTERNS:
        t = pat.sub(rep, t)
    t = " ".join(t.split())
    return t if len(t) <= limit else t[: limit - 1] + "…"

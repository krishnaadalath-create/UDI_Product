import socket

import pytest

from udi.sdk.egress import EgressDenied, EgressPolicy


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    table = {"api.example.com": ["93.184.216.34"], "erp.corp": ["10.4.5.6"], "meta.evil": ["169.254.169.254"], "rebind.evil": ["93.184.216.34", "127.0.0.1"],
             "local.test": ["127.0.0.1"], "v6.example": ["2606:2800:220:1:248:1893:25c8:1946"], "ula.corp": ["fd00::1"], "mapped.evil": ["::ffff:10.0.0.1"]}

    def gai(host, port, *a, **k):
        if host in table:
            return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in table[host]]
        try:
            socket.inet_pton(socket.AF_INET, host); return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]
        except OSError:
            raise socket.gaierror("nope")
    monkeypatch.setattr(socket, "getaddrinfo", gai)


def test_default_policy_allows_public_only():
    p = EgressPolicy()
    assert p.resolve("api.example.com", 443) == ["93.184.216.34"] and p.resolve("v6.example", 443)
    for bad in ("erp.corp", "meta.evil", "local.test", "ula.corp", "mapped.evil", "127.0.0.1", "10.0.0.1", "100.64.1.1", "0.0.0.0", "nope.invalid"):
        with pytest.raises(EgressDenied):
            p.resolve(bad, 443)


def test_one_bad_record_poisons_the_name_dns_rebinding_style():
    with pytest.raises(EgressDenied, match="forbidden"):
        EgressPolicy().resolve("rebind.evil", 443)


def test_metadata_is_never_allowed_even_with_everything_enabled():
    p = EgressPolicy(allow_private=True, allow_loopback=True)
    for h in ("meta.evil", "169.254.169.254", "metadata.google.internal", "Metadata.Google.Internal."):
        with pytest.raises(EgressDenied):
            p.resolve(h, 80)


def test_private_and_loopback_are_separate_switches():
    assert EgressPolicy(allow_private=True).resolve("erp.corp", 443) == ["10.4.5.6"]
    with pytest.raises(EgressDenied):
        EgressPolicy(allow_private=True).resolve("local.test", 443)
    assert EgressPolicy(allow_loopback=True).resolve("local.test", 443) == ["127.0.0.1"]
    with pytest.raises(EgressDenied):
        EgressPolicy(allow_loopback=True).resolve("erp.corp", 443)


def test_allowlist_restricts_to_listed_hosts_and_suffixes():
    p = EgressPolicy(allow_private=True, allowed_hosts=("erp.corp", ".example.com"))
    assert p.resolve("erp.corp", 443) and p.resolve("api.example.com", 443)
    with pytest.raises(EgressDenied, match="allowlist"):
        p.resolve("v6.example", 443)


def test_scheme_rules_and_env_parsing(monkeypatch):
    p = EgressPolicy()
    p.check_scheme("https")
    for s in ("http", "ftp", "file", "gopher"):
        with pytest.raises(EgressDenied):
            p.check_scheme(s)
    EgressPolicy(require_https=False).check_scheme("http")
    monkeypatch.setenv("UDI_ALLOW_PRIVATE_CONNECTORS", "1"); monkeypatch.setenv("UDI_CONNECTOR_ALLOWED_HOSTS", "A.corp, .b.com")
    e = EgressPolicy.from_env()
    assert e.allow_private and not e.allow_loopback and e.require_https and e.allowed_hosts == ("a.corp", ".b.com")

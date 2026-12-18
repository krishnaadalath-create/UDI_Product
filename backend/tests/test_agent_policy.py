import os
import socket

import pytest

from udi.agent.policy import AgentPolicy, LocalSecrets, PolicyDenied, SecretMissing
from udi.sdk.egress import EgressPolicy, get_policy, policy_context, set_policy_for_tests


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    table = {"erp.corp.local": ["10.4.5.6"], "api.corp.local": ["10.4.9.9"], "mixed.corp.local": ["10.4.5.7", "172.16.0.9"], "evil.example.com": ["93.184.216.34"],
             "meta.evil": ["169.254.169.254"], "pub.example.com": ["93.184.216.34"], "db.corp.local": ["10.9.0.5"]}

    def gai(host, port, *a, **k):
        if host in table:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in table[host]]
        try:
            socket.inet_pton(socket.AF_INET, host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]
        except OSError:
            raise socket.gaierror("nope")
    monkeypatch.setattr(socket, "getaddrinfo", gai)


def pol(**o):
    base = dict(allowed_types={"rest", "sftp", "database", "csv", "fusion", "soap", "json", "excel"}, allowed_hosts=[".corp.local"], allowed_dirs=[], require_https=False)
    return AgentPolicy(**{**base, **o})


def denied(p, t, s, match):
    with pytest.raises(PolicyDenied, match=match):
        p.check(t, s)


def test_default_deny_everything_when_nothing_is_configured():
    p = AgentPolicy()
    denied(p, "rest", {"base_url": "https://erp.corp.local"}, "not allowed on this agent")
    denied(AgentPolicy(allowed_types={"rest"}), "rest", {"base_url": "https://erp.corp.local"}, "no allowed hosts")
    denied(AgentPolicy(allowed_types={"csv"}), "csv", {"base_dir": "/data"}, "no allowed directories")


def test_host_rules_name_suffix_wildcard_port_and_cidr():
    pol(allowed_hosts=[".corp.local"]).check("rest", {"base_url": "https://erp.corp.local/api"})
    pol(allowed_hosts=["*.corp.local"]).check("rest", {"base_url": "https://erp.corp.local"})
    pol(allowed_hosts=["erp.corp.local"]).check("rest", {"base_url": "https://erp.corp.local"})
    denied(pol(allowed_hosts=["erp.corp.local"]), "rest", {"base_url": "https://api.corp.local"}, "not on this agent's allowlist")
    pol(allowed_hosts=["erp.corp.local:443"]).check("rest", {"base_url": "https://erp.corp.local"})
    denied(pol(allowed_hosts=["erp.corp.local:8443"]), "rest", {"base_url": "https://erp.corp.local"}, "allowlist")
    pol(allowed_hosts=["10.4.0.0/16"]).check("rest", {"base_url": "https://erp.corp.local"})
    denied(pol(allowed_hosts=["10.5.0.0/16"]), "rest", {"base_url": "https://erp.corp.local"}, "allowlist")
    denied(pol(allowed_hosts=[".other.local"]), "rest", {"base_url": "https://erp.corp.local"}, "allowlist")
    pol(allowed_hosts=["10.4.5.6"]).check("rest", {"base_url": "http://10.4.5.6:8080"})  # IP literal needs an IP/CIDR rule
    denied(pol(allowed_hosts=[".corp.local"]), "rest", {"base_url": "http://10.4.5.6:8080"}, "allowlist")


def test_every_resolved_address_must_be_inside_the_rule():
    denied(pol(allowed_hosts=["10.4.0.0/16"]), "rest", {"base_url": "https://mixed.corp.local"}, "allowlist")  # one record is 172.16.x
    pol(allowed_hosts=["10.4.0.0/16", "172.16.0.0/12"]).check("rest", {"base_url": "https://mixed.corp.local"})


def test_metadata_and_public_internet_are_unreachable_unless_explicitly_listed():
    denied(pol(allowed_hosts=["*"]), "rest", {"base_url": "http://169.254.169.254/latest"}, "forbidden|allowlist")
    denied(pol(allowed_hosts=["169.254.0.0/16"]), "rest", {"base_url": "http://169.254.169.254/latest"}, "forbidden")  # even if listed
    denied(pol(), "rest", {"base_url": "https://evil.example.com"}, "allowlist")
    pol(allowed_hosts=["pub.example.com"]).check("rest", {"base_url": "https://pub.example.com"})
    denied(pol(allowed_hosts=[".corp.local"]), "rest", {"base_url": "http://127.0.0.1:9000"}, "loopback")
    pol(allowed_hosts=["127.0.0.0/8"], allow_loopback=True).check("rest", {"base_url": "http://127.0.0.1:9000"})  # dev switch only


def test_every_url_like_setting_is_a_destination():
    p = pol(allowed_hosts=["erp.corp.local"])
    p.check("rest", {"base_url": "https://erp.corp.local", "auth_type": "oauth2_client_credentials", "token_url": "https://erp.corp.local/tok"})
    denied(p, "rest", {"base_url": "https://erp.corp.local", "token_url": "https://evil.example.com/tok"}, "allowlist")  # a sneaky second URL
    denied(p, "soap", {"endpoint_url": "https://erp.corp.local/s", "wsdl_url": "https://evil.example.com/w"}, "allowlist")
    denied(p, "fusion", {"base_url": "https://erp.corp.local", "something_url": "ftp://evil.example.com/x"}, "allowlist")
    denied(p, "rest", {"base_url": "not a url"}, "cannot determine")
    denied(p, "sftp", {"port": 22}, "needs a host")
    p2 = pol(allowed_hosts=["erp.corp.local"])
    p2.check("sftp", {"host": "erp.corp.local"})
    denied(p2, "sftp", {"host": "evil.example.com"}, "allowlist")


def test_database_destinations():
    p = pol(allowed_hosts=["db.corp.local"], allowed_dirs=[])
    p.check("database", {"url": "postgresql+psycopg://db.corp.local:5432/hr"})
    denied(p, "database", {"url": "postgresql://evil.example.com/hr"}, "allowlist")
    denied(p, "database", {"url": "sqlite:///C:/secret/x.db"}, "no allowed directories")
    denied(p, "database", {"url": "garbage"}, "cannot determine|not valid")


def test_directories_are_confined_including_dotdot_and_prefix_tricks(tmp_path):
    ok, other = tmp_path / "data", tmp_path / "data-evil"
    for d in (ok, other, ok / "sub"):
        d.mkdir(parents=True, exist_ok=True)
    p = pol(allowed_dirs=[str(ok)])
    p.check("csv", {"base_dir": str(ok)}); p.check("csv", {"base_dir": str(ok / "sub")}); p.check("json", {"base_dir": str(ok / "sub" / "..")})
    for bad in (str(other), str(tmp_path), str(ok / ".." / "data-evil"), "", "/etc"):
        denied(p, "csv", {"base_dir": bad}, "outside this agent's allowed directories|a directory is required")
    denied(p, "rest", {"base_url": "https://erp.corp.local", "ca_bundle": str(tmp_path / "x.pem")}, "outside")  # control plane cannot point the agent at arbitrary files


def test_type_allowlist_and_from_config_and_egress_policy():
    p = AgentPolicy.from_config({"allowed_types": ["rest"], "allowed_hosts": ["erp.corp.local"], "require_https": False})
    p.check("rest", {"base_url": "http://erp.corp.local"})
    denied(p, "sftp", {"host": "erp.corp.local"}, "'sftp' is not allowed")
    e = p.egress_policy()
    assert e.allow_private and not e.allow_loopback and not e.require_https
    assert AgentPolicy().egress_policy().require_https


def test_policy_context_is_isolated_from_the_process_policy():
    set_policy_for_tests(EgressPolicy())  # process policy: production defaults
    try:
        assert not get_policy().allow_private
        with policy_context(EgressPolicy(allow_private=True)):
            assert get_policy().allow_private
        assert not get_policy().allow_private  # restored
    finally:
        set_policy_for_tests(None)


def test_local_secrets_from_file_and_environment(tmp_path):
    f = tmp_path / "s.json"
    f.write_text('{"crm-token": "T-FILE"}')
    s = LocalSecrets(str(f), environ={"UDI_AGENT_SECRET_DB_PASSWORD": "P-ENV", "UDI_AGENT_SECRET_CRM_TOKEN": "SHOULD-LOSE"})
    assert s.resolve({"token": "crm-token", "password": "db.password"}) == {"token": "T-FILE", "password": "P-ENV"}  # file wins
    with pytest.raises(SecretMissing, match="'nope' is not defined"):
        s.get("nope")
    for bad in ("../x", "a b", "", "x" * 200, "a;b"):
        with pytest.raises(SecretMissing, match="invalid secret reference"):
            s.get(bad)
    assert LocalSecrets(None, environ={}).resolve({}) == {}

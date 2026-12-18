import pytest

from udi.notifications import render
from udi.notifications.safety import UnsafeDestination, check_recipients, check_url, redact


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    """Deterministic name resolution: no real network in unit tests."""
    import socket
    table = {"hooks.example.com": "93.184.216.34", "internal.corp": "10.1.2.3", "meta.evil": "169.254.169.254",
             "rebind.evil": "127.0.0.1", "localhost": "127.0.0.1"}

    def gai(host, port, *a, **k):
        if host in table:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], port))]
        try:
            socket.inet_pton(socket.AF_INET, host); return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]
        except OSError:
            pass
        try:
            socket.inet_pton(socket.AF_INET6, host); return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (host, port, 0, 0))]
        except OSError:
            raise socket.gaierror("unknown host")
    monkeypatch.setattr(socket, "getaddrinfo", gai)


@pytest.mark.parametrize("url", ["https://127.0.0.1/x", "https://localhost/x", "https://169.254.169.254/latest/meta-data", "https://10.0.0.5/",
                                 "https://192.168.1.1/", "https://[::1]/", "https://[::ffff:127.0.0.1]/", "https://100.64.0.9/",
                                 "https://internal.corp/h", "https://meta.evil/h", "https://rebind.evil/h", "https://0.0.0.0/",
                                 "https://2130706433/", "https://0x7f.1/", "https://nope.invalid/"])
def test_private_and_internal_destinations_are_blocked(url):
    with pytest.raises(UnsafeDestination):
        check_url(url)


@pytest.mark.parametrize("url,msg", [("http://hooks.example.com/x", "https"), ("ftp://hooks.example.com/x", "https"),
                                     ("https://user:pw@hooks.example.com/x", "credentials"), ("https:///path", "host"),
                                     ("https://hooks.example.com:99999/x", "port")])
def test_scheme_credentials_and_port_rules(url, msg):
    with pytest.raises(UnsafeDestination, match=msg):
        check_url(url)


def test_public_https_is_allowed_and_dev_override_works():
    assert check_url("https://hooks.example.com/services/T0/B0/xyz") == "https://hooks.example.com/services/T0/B0/xyz"
    assert check_url("http://127.0.0.1:8080/h", allow_private=True, allow_http=True)
    with pytest.raises(UnsafeDestination):
        check_url("http://127.0.0.1:8080/h", allow_private=True)  # http still needs its own flag


def test_recipients_validation():
    assert check_recipients(["a@acme.com", "b.c@sub.acme.org"]) == ["a@acme.com", "b.c@sub.acme.org"]
    for bad in ([], ["nope"], ["a@b"], ["a@acme.com\nBcc: x@evil.com"], ["a@acme.com,b@acme.com"], ["<a@acme.com>"], ["x@acme.com"] * 21):
        with pytest.raises(UnsafeDestination):
            check_recipients(bad)


def test_redaction_removes_credentials_and_truncates():
    r = redact("connect failed password=hunter2 token: abcDEF123 Authorization: Bearer abcdefghijklmnop url=https://bob:s3cr3t@db.host/x")
    for leak in ("hunter2", "abcDEF123", "abcdefghijklmnop", "s3cr3t"):
        assert leak not in r
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6.eyJzdWIiOiIxMjM0NTY3ODkw.SflKxwRJSMeKKF2QT4fwpMeJf36"
    assert jwt not in redact(f"bad token {jwt}") and "***" in redact(f"bad {jwt}")
    long = redact("x " * 500, limit=50)
    assert len(long) <= 50 and long.endswith("…")
    assert redact(None) == "" and redact("line1\n\nline2") == "line1 line2"


P = {"event": "execution.failed", "severity": "error", "title": "Execution FAILED: <script>alert(1)</script> (PROD)\r\nBcc: evil@x.com",
     "facts": [["Integration", "a<b>&c"], ["Status", "FAILED"]], "details": ["target t: FAILED — <img src=x onerror=1>"],
     "link": "https://udi.example/executions/1", "at": "2026-12-17T10:00:00Z"}


def test_email_subject_is_single_line_and_html_is_escaped():
    subj = render.subject(P)
    assert "\n" not in subj and "\r" not in subj and subj.startswith("[UDI]")
    h = render.to_html(P)
    assert "<script>" not in h and "&lt;script&gt;" in h and "<img" not in h and "a&lt;b&gt;&amp;c" in h
    assert "href='https://udi.example/executions/1'" in h
    assert "javascript:" not in render.to_html({**P, "link": "javascript:alert(1)"})  # only http(s) links are rendered


def test_teams_card_is_a_valid_adaptive_card_envelope():
    c = render.to_teams_card(P)
    assert c["type"] == "message" and c["attachments"][0]["contentType"] == "application/vnd.microsoft.card.adaptive"
    body = c["attachments"][0]["content"]
    assert body["type"] == "AdaptiveCard" and body["version"] == "1.4" and body["body"][0]["color"] == "attention"
    assert {"title": "Status", "value": "FAILED"} in body["body"][1]["facts"]
    assert body["actions"][0]["url"] == "https://udi.example/executions/1"
    assert "actions" not in render.to_teams_card({**P, "link": "file:///etc/passwd"})["attachments"][0]["content"]
    assert "FAILED" in render.to_text(P) and "Open in UDI" in render.to_text(P)

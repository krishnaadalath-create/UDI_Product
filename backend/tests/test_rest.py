import socket

import pytest

from api_fake import FakeApi, make_ca_and_leaf
from udi.connectors.rest_connector import RestConnector
from udi.sdk import ConnectionConfig, ConnectorError
from udi.sdk.egress import EgressPolicy, set_policy_for_tests


@pytest.fixture(autouse=True)
def dev_policy():
    set_policy_for_tests(EgressPolicy(allow_loopback=True, require_https=False))
    yield
    set_policy_for_tests(None)


@pytest.fixture
def srv():
    made = []

    def make(handler=None, **kw):
        s = FakeApi(handler, **kw)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()


def rest(base, **settings):
    c = RestConnector(ConnectionConfig(connector_type="rest", settings={"base_url": base, "max_retries": 3, **settings}))
    c.sleeps = []
    c.http._sleep = c.sleeps.append  # no real waiting; record what would have been slept
    return c


def rows(c, obj="/employees", **opts):
    return [r for b in c.read(obj, batch_size=1000, options=opts) for r in b.records]


DATA = [{"id": i, "name": f"n{i}", "addr": {"city": f"c{i}"}, "tags": ["a"]} for i in range(1, 26)]


# ------------------------------------------------------------------ pagination
def test_offset_pagination_flattens_records_and_stops_on_empty_page(srv):
    def h(r):
        off, lim = int(r.query.get("offset", 0)), int(r.query.get("limit", 10))
        return 200, {}, {"data": {"items": DATA[off:off + lim]}}
    s = srv(h)
    got = rows(rest(s.base), records_path="data.items", page_size=10, pagination={"type": "offset"})
    assert [r["id"] for r in got] == list(range(1, 26)) and got[0]["addr_city"] == "c1" and got[0]["tags"] == '["a"]'
    assert [(r.query["offset"], r.query["limit"]) for r in s.requests] == [("0", "10"), ("10", "10"), ("20", "10"), ("25", "10")]


def test_offset_pagination_stops_at_total(srv):
    s = srv(lambda r: (200, {}, {"total": 25, "rows": DATA[int(r.query["offset"]):int(r.query["offset"]) + 10]}))
    assert len(rows(rest(s.base), records_path="rows", page_size=10, pagination={"type": "offset", "total_path": "total"})) == 25
    assert len(s.requests) == 3  # no wasted empty-page request


def test_page_number_pagination(srv):
    s = srv(lambda r: (200, {}, {"results": DATA[(int(r.query["page"]) - 1) * 10:int(r.query["page"]) * 10], "pages": 3}))
    got = rows(rest(s.base), records_path="results", page_size=10, pagination={"type": "page", "total_pages_path": "pages", "size_param": "size"})
    assert len(got) == 25 and [r.query["page"] for r in s.requests] == ["1", "2", "3"] and s.requests[0].query["size"] == "10"


def test_cursor_pagination(srv):
    def h(r):
        i = int(r.query.get("cursor", 0))
        return 200, {}, {"items": DATA[i:i + 10], "next_cursor": str(i + 10) if i + 10 < 25 else None}
    s = srv(h)
    assert len(rows(rest(s.base), records_path="items", pagination={"type": "cursor"})) == 25 and len(s.requests) == 3


def test_next_url_and_link_header_pagination_with_resume_cursor(srv):
    def h(r):
        i = int(r.query.get("p", 0))
        nxt = f"/employees?p={i + 1}" if i < 2 else None
        return 200, ({"Link": f'<{nxt}>; rel="next"'} if nxt else {}), {"items": DATA[i * 10:(i + 1) * 10], "next": nxt}
    s = srv(h)
    assert len(rows(rest(s.base), records_path="items", pagination={"type": "next_url"})) == 25
    assert len(rows(rest(s.base), records_path="items", pagination={"type": "link_header"})) == 25
    # every batch that is not the last carries an opaque cursor that resumes at the next page
    batches = list(rest(s.base).read("/employees", batch_size=1000, options={"records_path": "items", "pagination": {"type": "next_url"}}))
    assert batches[0].next_cursor and batches[-1].next_cursor is None
    resumed = [r for b in rest(s.base).read("/employees", batch_size=1000, cursor=batches[0].next_cursor,
                                            options={"records_path": "items", "pagination": {"type": "next_url"}}) for r in b.records]
    assert [r["id"] for r in resumed] == list(range(11, 26))


def test_api_cannot_redirect_the_connector_to_another_host_via_next_link(srv):
    other = srv(lambda r: (200, {}, {"items": [{"id": 99}], "next": None}))
    s = srv(lambda r: (200, {}, {"items": [{"id": 1}], "next": other.base + "/steal"}))
    with pytest.raises(ConnectorError) as e:
        rows(rest(s.base), records_path="items", pagination={"type": "next_url"})
    assert e.value.code == "EGRESS_DENIED" and other.requests == []


def test_records_path_shapes_and_bad_shapes(srv):
    s = srv(lambda r: (200, {}, {"single": {"id": 1}, "list": [1, 2], "str": "x", "none": None}))
    c = rest(s.base)
    assert rows(c, records_path="single") == [{"id": 1}] and rows(c, records_path="list") == [{"value": 1}, {"value": 2}]
    assert rows(c, records_path="none") == [] and rows(c, records_path="missing.path") == []
    with pytest.raises(ConnectorError, match="list of objects"):
        rows(c, records_path="str")
    with pytest.raises(ConnectorError, match="invalid path"):
        rows(c, records_path="a;b")
    with pytest.raises(ConnectorError, match="max_pages"):
        rows(rest(srv(lambda r: (200, {}, {"d": [{"x": 1}]})).base), records_path="d", pagination={"type": "page", "max_pages": 3})


def test_schema_discovery_infers_types_from_one_page(srv):
    s = srv(lambda r: (200, {}, DATA[:5]))
    sch = rest(s.base).discover_schema("/employees")
    assert {f.name: f.type for f in sch.fields} == {"id": "integer", "name": "string", "addr_city": "string", "tags": "string"}
    assert len(s.requests) == 1
    with pytest.raises(ConnectorError) as e:
        rest(srv(lambda r: (200, {}, [])).base).discover_schema("/x")
    assert e.value.code == "EMPTY"


# ------------------------------------------------------------------ auth
def test_auth_schemes_are_applied_and_wrong_credentials_fail_permanently(srv):
    def h(r):
        ok = (r.headers.get("authorization") == "Basic dTpw" or r.headers.get("authorization") == "Bearer tok123"
              or r.headers.get("x-api-key") == "key9" or r.query.get("k") == "key9")
        return (200, {}, [{"id": 1}]) if ok else (401, {}, {"error": "no"})
    s = srv(h)
    for settings in ({"auth_type": "basic", "username": "u", "password": "p"}, {"auth_type": "bearer", "token": "tok123"},
                     {"auth_type": "api_key", "api_key": "key9"}, {"auth_type": "api_key", "api_key": "key9", "api_key_in": "query", "api_key_name": "k"}):
        assert rows(rest(s.base, **settings)) == [{"id": 1}], settings
    with pytest.raises(ConnectorError) as e:
        rows(rest(s.base, auth_type="bearer", token="WRONG-SECRET-VALUE"))
    assert e.value.code == "AUTH_FAILED" and not e.value.retryable and "WRONG-SECRET-VALUE" not in str(e.value)
    assert len([r for r in s.requests if r.headers.get("authorization") == "Bearer WRONG-SECRET-VALUE"]) == 1  # not retried


def test_oauth2_client_credentials_caches_refreshes_on_401_and_on_expiry(srv):
    state = {"issued": 0, "valid": None}

    def h(r):
        if r.path == "/token":
            state["issued"] += 1
            state["valid"] = f"T{state['issued']}"
            assert b"grant_type=client_credentials" in r.body and b"client_secret=s3" in r.body
            return 200, {}, {"access_token": state["valid"], "expires_in": 3600}
        return (200, {}, [{"id": 1}]) if r.headers.get("authorization") == f"Bearer {state['valid']}" else (401, {}, {})
    s = srv(h)
    c = rest(s.base, auth_type="oauth2_client_credentials", token_url=s.base + "/token", client_id="cid", client_secret="s3", scope="read")
    now = [1000.0]
    c.auth.clock = lambda: now[0]
    rows(c); rows(c)
    assert state["issued"] == 1  # cached across reads
    state["valid"] = "REVOKED"  # server rotates the token: one 401, one refresh, success
    assert rows(c) == [{"id": 1}] and state["issued"] == 2
    now[0] += 4000  # token expired locally
    rows(c)
    assert state["issued"] == 3
    bad = rest(s.base, auth_type="oauth2_client_credentials", token_url=s.base + "/nope", client_id="c", client_secret="x")
    state["valid"] = None
    srv_bad = srv(lambda r: (400, {}, {}))
    bad = rest(srv_bad.base, auth_type="oauth2_client_credentials", token_url=srv_bad.base + "/t", client_id="c", client_secret="x")
    with pytest.raises(ConnectorError) as e:
        rows(bad)
    assert e.value.code == "AUTH_FAILED" and "HTTP 400" in str(e.value)


def test_config_validation_messages(srv):
    v = lambda **s: RestConnector(ConnectionConfig(connector_type="rest", settings={"base_url": "https://x.test", **s})).validate_config(  # noqa: E731
        ConnectionConfig(connector_type="rest", settings={"base_url": "https://x.test", **s}))
    assert v() == [] and "absolute URL" in v(base_url="nope")[0]
    assert any("embedded" in p for p in v(base_url="https://u:p@x.test"))
    assert any("password is required" in p for p in v(auth_type="basic", username="u"))
    assert any("client_secret" in p for p in v(auth_type="oauth2_client_credentials", token_url="https://t", client_id="c"))
    with pytest.raises(ConnectorError):
        RestConnector(ConnectionConfig(connector_type="rest", settings={"base_url": "https://x.test", "auth_type": "kerberos"}))


# ------------------------------------------------------------------ resilience
def test_429_honours_retry_after_then_succeeds_and_gives_up_cleanly(srv):
    calls = {"n": 0}

    def h(r):
        calls["n"] += 1
        return (429, {"Retry-After": "2"}, {}) if calls["n"] <= 2 else (200, {}, [{"id": 1}])
    s = srv(h)
    c = rest(s.base)
    assert rows(c) == [{"id": 1}] and c.sleeps == [2.0, 2.0]
    always = rest(srv(lambda r: (429, {"Retry-After": "1"}, {})).base, max_retries=2)
    with pytest.raises(ConnectorError) as e:
        rows(always)
    assert e.value.code == "HTTP_429" and e.value.retryable and always.sleeps == [1.0, 1.0]
    huge = rest(srv(lambda r: (503, {"Retry-After": "99999"}, {})).base, max_retries=1)
    with pytest.raises(ConnectorError):
        rows(huge)
    assert huge.sleeps == [30.0]  # a hostile Retry-After cannot stall a worker for hours


def test_get_retries_5xx_but_4xx_is_permanent_and_not_retried(srv):
    n = {"c": 0}
    s = srv(lambda r: (503, {}, {}) if (n.__setitem__("c", n["c"] + 1) or n["c"] < 3) else (200, {}, [{"id": 1}]))
    c = rest(s.base)
    assert rows(c) == [{"id": 1}] and len(s.requests) == 3 and len(c.sleeps) == 2 and c.sleeps[1] > c.sleeps[0]  # backoff grows
    s404 = srv(lambda r: (404, {}, {}))
    with pytest.raises(ConnectorError) as e:
        rows(rest(s404.base))
    assert e.value.code == "NOT_FOUND" and not e.value.retryable and len(s404.requests) == 1


def test_rate_limit_spaces_requests(srv):
    s = srv(lambda r: (200, {}, {"d": [{"x": 1}]}))
    c = RestConnector(ConnectionConfig(connector_type="rest", settings={"base_url": s.base, "rate_limit_per_second": 2}))
    t = [0.0]
    slept = []
    c.http._clock = lambda: t[0]
    c.http._sleep = lambda x: (slept.append(round(x, 3)), t.__setitem__(0, t[0] + x))
    for _ in range(3):
        rows(c, records_path="d")
    assert slept == [0.5, 0.5]  # 2 requests/second: the 2nd and 3rd are delayed by half a second each


def test_timeout_and_oversized_responses_fail_safely(srv):
    slow = srv(delay=1.0)
    with pytest.raises(ConnectorError) as e:
        rows(rest(slow.base, timeout_seconds="0.2", max_retries=0))
    assert e.value.code == "TIMEOUT" and e.value.retryable
    big = srv(lambda r: (200, {}, "x" * 3_000_000))
    with pytest.raises(ConnectorError) as e2:
        rows(rest(big.base, max_response_mb="1"))
    assert e2.value.code == "TOO_LARGE"
    dead = rest("http://127.0.0.1:9", max_retries=0)
    with pytest.raises(ConnectorError) as e3:
        rows(dead)
    assert e3.value.code == "NETWORK" and e3.value.retryable


def test_test_connection(srv):
    s = srv(lambda r: (200, {}, {}) if r.path == "/health" else (500, {}, {}))
    rest(s.base, test_path="/health").test_connection()
    with pytest.raises(ConnectorError) as e:
        rest(s.base, test_path="/bad", max_retries=0).test_connection()
    assert e.value.retryable
    with pytest.raises(ConnectorError) as e2:
        rest(srv(lambda r: (403, {}, {})).base).test_connection()
    assert e2.value.code == "AUTH_FAILED"


# ------------------------------------------------------------------ egress / SSRF / redirects
def test_default_policy_blocks_loopback_private_and_metadata_before_any_request(srv):
    set_policy_for_tests(EgressPolicy())  # production defaults
    s = srv()
    for base in (s.base, "http://169.254.169.254", "http://10.0.0.5", "https://localhost"):
        with pytest.raises(ConnectorError) as e:
            rows(rest(base, max_retries=0))
        assert e.value.code == "EGRESS_DENIED", base
    assert s.requests == []


def test_https_required_by_default(srv):
    set_policy_for_tests(EgressPolicy(allow_loopback=True))  # loopback allowed, but http is not
    with pytest.raises(ConnectorError, match="only https"):
        rows(rest(srv().base))


def test_object_names_cannot_escape_the_base_url(srv):
    s = srv()
    c = rest(s.base + "/v1")
    for bad in ("http://evil.test/x", "//evil.test/x", "../admin", "a/../../b", "https://evil.test"):
        with pytest.raises(ConnectorError, match="relative"):
            rows(c, bad)
    assert s.requests == []


def test_redirects_are_not_followed_by_default(srv):
    target = srv(lambda r: (200, {}, [{"id": 1}]))
    s = srv(lambda r: (302, {"Location": target.base + "/x"}, {}))
    with pytest.raises(ConnectorError) as e:
        rows(rest(s.base))
    assert "HTTP_302" == e.value.code and target.requests == []


def test_followed_redirects_are_revalidated_and_never_forward_credentials(srv):
    target = srv(lambda r: (200, {}, [{"id": 1}]))
    s = srv(lambda r: (302, {"Location": target.base.replace("127.0.0.1", "localhost") + "/x"}, {}))  # different origin
    got = rows(rest(s.base, follow_redirects="true", auth_type="bearer", token="TOPSECRET"))
    assert got == [{"id": 1}] and "authorization" not in target.requests[0].headers  # credential dropped at the origin change
    assert s.requests[0].headers["authorization"] == "Bearer TOPSECRET"
    evil = srv(lambda r: (302, {"Location": "http://169.254.169.254/latest/meta-data"}, {}))
    with pytest.raises(ConnectorError) as e:
        rows(rest(evil.base, follow_redirects="true"))
    assert e.value.code == "EGRESS_DENIED"
    loop = srv(lambda r: (302, {"Location": "/again"}, {}))
    with pytest.raises(ConnectorError):  # redirect loops are bounded
        rows(rest(loop.base, follow_redirects="true"))
    assert len(loop.requests) <= 5


def test_dns_is_resolved_once_and_the_validated_address_is_the_one_connected_to(srv, monkeypatch):
    s = srv(lambda r: (200, {}, [{"id": 1}]))
    calls = []
    real = socket.getaddrinfo

    def fake(host, port, *a, **k):
        if host == "api.test":
            calls.append(host)
            # a rebinding server answers 127.0.0.1 first (passes dev policy) and something else afterwards
            ip = "127.0.0.1" if len(calls) == 1 else "203.0.113.9"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
        return real(host, port, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    assert rows(rest(s.hostbase("api.test"))) == [{"id": 1}]
    assert calls == ["api.test"]  # the HTTP stack never re-resolved the name
    assert s.requests[0].headers["host"] == f"api.test:{s.port}"  # virtual-host routing still works


def test_tls_pins_the_ip_but_verifies_the_certificate_against_the_hostname(srv, tmp_path, monkeypatch):
    ca, cert, key = make_ca_and_leaf(tmp_path, ("api.test",))
    s = srv(lambda r: (200, {}, [{"id": 1}]), tls=(cert, key))
    set_policy_for_tests(EgressPolicy(allow_loopback=True))  # https required (default)
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))] if h in ("api.test", "other.test") else real(h, p, *a, **k))
    assert rows(rest(s.hostbase("api.test"), ca_bundle=ca)) == [{"id": 1}]  # name matches the cert: OK although we dial 127.0.0.1
    with pytest.raises(ConnectorError) as e:  # same server, but we claim to be other.test: certificate does not match the name
        rows(rest(s.hostbase("other.test"), ca_bundle=ca, max_retries=0))
    assert e.value.code == "NETWORK"
    with pytest.raises(ConnectorError):  # an unknown CA is rejected (verification is genuinely on)
        rows(rest(s.hostbase("api.test"), max_retries=0))
    assert rows(rest(s.hostbase("api.test"), verify_tls="false")) == [{"id": 1}]  # explicit opt-out still works


def test_proxy_environment_variables_cannot_bypass_the_egress_policy(srv, monkeypatch):
    s = srv(lambda r: (200, {}, [{"id": 1}]))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9"); monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    assert rows(rest(s.base)) == [{"id": 1}]  # trust_env=False: the unreachable proxy is ignored


# ------------------------------------------------------------------ writes
RECS = [{"id": i, "name": f"n{i}"} for i in range(1, 5)]


def test_per_record_post_with_idempotency_keys_and_external_ids(srv):
    s = srv(lambda r: (201, {}, {"data": {"id": f"ext-{r.json()['id']}"}}))
    res = rest(s.base).write("/employees", RECS, idempotency_key="run1:t:0", options={"idempotency_header": "Idempotency-Key", "id_path": "data.id"})
    assert res.written == 4 and res.external_ids == ["ext-1", "ext-2", "ext-3", "ext-4"]
    assert [r.headers["idempotency-key"] for r in s.requests] == [f"run1:t:0:{i}" for i in range(4)]
    assert s.requests[0].json() == RECS[0] and s.requests[0].headers["content-type"] == "application/json"


def test_batch_mode_wraps_and_splits_batches(srv):
    s = srv(lambda r: (200, {}, {}))
    res = rest(s.base).write("/bulk", RECS, idempotency_key="k", options={"mode": "batch", "body_key": "employees", "batch_max": 3, "method": "PUT"})
    assert res.written == 4 and [r.method for r in s.requests] == ["PUT", "PUT"]
    assert s.requests[0].json() == {"employees": RECS[:3]} and s.requests[1].json() == {"employees": RECS[3:]}


def test_path_template_is_url_encoded_so_ids_cannot_change_the_path(srv):
    s = srv(lambda r: (200, {}, {}))
    rest(s.base).write("/x", [{"id": "../admin"}, {"id": "a b/c"}], idempotency_key="k", options={"method": "PUT", "path_template": "/employees/{id}"})
    assert [r.raw_path for r in s.requests] == ["/employees/..%2Fadmin", "/employees/a%20b%2Fc"]
    with pytest.raises(ConnectorError, match="needs field 'id'"):
        rest(s.base).write("/x", [{"name": "x"}], idempotency_key="k", options={"path_template": "/e/{id}"})


def test_duplicate_statuses_count_as_already_applied(srv):
    s = srv(lambda r: (409, {}, {}) if r.json()["id"] in (2, 3) else (201, {}, {}))
    res = rest(s.base).write("/e", RECS, idempotency_key="k", options={"duplicate_statuses": [409]})
    assert res.written == 4


def test_permanent_rejection_names_the_record_and_never_echoes_server_text_by_default(srv):
    s = srv(lambda r: (422, {}, {"message": "ssn 123-45-6789 invalid"}) if r.json()["id"] == 3 else (201, {}, {}))
    with pytest.raises(ConnectorError) as e:
        rest(s.base).write("/e", RECS, idempotency_key="k", options={"idempotency_header": "Idempotency-Key"})
    assert "record 3 of 4" in str(e.value) and "HTTP 422" in str(e.value) and "123-45" not in str(e.value) and not e.value.retryable
    with pytest.raises(ConnectorError) as e2:  # opt-in diagnostic text
        rest(s.base).write("/e", RECS, idempotency_key="k", options={"error_path": "message"})
    assert "ssn" in str(e2.value)


def test_partial_write_without_idempotency_is_not_retried_to_avoid_duplicates(srv):
    s = srv(lambda r: (500, {}, {}) if r.json()["id"] == 3 else (201, {}, {}))
    c = rest(s.base)
    with pytest.raises(ConnectorError) as e:
        c.write("/e", RECS, idempotency_key="k", options={})
    assert e.value.code == "PARTIAL_WRITE" and not e.value.retryable and "2 of 4" in str(e.value) and "idempotency" in str(e.value)
    assert [r.json()["id"] for r in s.requests] == [1, 2, 3]  # record 3 was NOT re-sent and 1-2 were not replayed


def test_first_record_failure_is_still_retryable_because_nothing_was_applied(srv):
    s = srv(lambda r: (503, {}, {}))
    with pytest.raises(ConnectorError) as e:
        rest(s.base, max_retries=0).write("/e", RECS, idempotency_key="k", options={})
    assert e.value.code == "HTTP_503" and e.value.retryable


def test_with_idempotency_header_a_flaky_5xx_is_retried_in_place_and_ends_fully_applied(srv):
    seen = {}

    def h(r):
        k = r.headers["idempotency-key"]
        seen[k] = seen.get(k, 0) + 1
        return (500, {}, {}) if (r.json()["id"] == 3 and seen[k] == 1) else (201, {}, {})
    s = srv(h)
    c = rest(s.base)
    assert c.write("/e", RECS, idempotency_key="k", options={"idempotency_header": "Idempotency-Key"}).written == 4
    assert seen["k:2"] == 2 and all(seen[f"k:{i}"] == 1 for i in (0, 1, 3))  # only the failed call was replayed, with the SAME key
    assert len(c.sleeps) == 1


def test_post_5xx_without_idempotency_is_never_blindly_replayed_but_429_is(srv):
    s = srv(lambda r: (500, {}, {}))
    with pytest.raises(ConnectorError):
        rest(s.base).write("/e", RECS[:1], idempotency_key="k", options={})
    assert len(s.requests) == 1
    n = {"c": 0}
    s2 = srv(lambda r: (429, {"Retry-After": "1"}, {}) if (n.__setitem__("c", n["c"] + 1) or n["c"] == 1) else (201, {}, {}))
    assert rest(s2.base).write("/e", RECS[:1], idempotency_key="k", options={}).written == 1 and len(s2.requests) == 2  # 429 = rejected, safe


def test_option_validation(srv):
    c = rest(srv().base)
    with pytest.raises(ConnectorError, match="method"):
        c.write("/e", RECS, idempotency_key="k", options={"method": "DELETE"})
    with pytest.raises(ConnectorError, match="mode"):
        c.write("/e", RECS, idempotency_key="k", options={"mode": "stream"})
    with pytest.raises(ConnectorError, match="pagination"):
        rows(c, pagination={"type": "magic"})
    caps = RestConnector.capabilities()
    assert caps.can_read and caps.can_write and caps.pagination and not caps.idempotency

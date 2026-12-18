import base64
import hashlib
import re
import xml.etree.ElementTree as ET

import pytest

from api_fake import FakeApi
from udi.connectors.soap_connector import SoapConnector
from udi.sdk import ConnectionConfig, ConnectorError
from udi.sdk.egress import EgressPolicy, set_policy_for_tests

NS11 = "http://schemas.xmlsoap.org/soap/envelope/"
NS12 = "http://www.w3.org/2003/05/soap-envelope"
TNS = "http://hr.example.com/ws"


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


def soap(endpoint, **settings):
    c = SoapConnector(ConnectionConfig(connector_type="soap", settings={"endpoint_url": endpoint, "namespace": TNS, "max_retries": 2, **settings}))
    c.sleeps = []
    c.http._sleep = c.sleeps.append
    return c


def envelope(inner, ns=NS11):
    return f'<?xml version="1.0"?><s:Envelope xmlns:s="{ns}"><s:Body>{inner}</s:Body></s:Envelope>'


def employees(items):
    xs = "".join(f'<Employee id="{i}"><Name>{n}</Name><Address><City>{c}</City></Address><Phone>1</Phone><Phone>2</Phone></Employee>' for i, n, c in items)
    return envelope(f'<GetEmployeesResponse xmlns="{TNS}">{xs}</GetEmployeesResponse>')


def req_xml(r):
    root = ET.fromstring(r.body)
    body = next(e for e in root if e.tag.endswith("Body"))
    return root, body, list(body)[0]


def test_request_envelope_soap_1_1_and_1_2_headers_namespaces_and_escaping(srv):
    s = srv(lambda r: (200, {}, employees([(1, "A", "X")])))
    soap(s.base).read("GetEmployees", batch_size=10, options={"params": {"dept": "R&D <x>", "filter": {"active": "true"}, "ids": [1, 2]}}).__next__()
    r = s.requests[0]
    root, body, op = req_xml(r)
    assert root.tag == f"{{{NS11}}}Envelope" and op.tag == f"{{{TNS}}}GetEmployees"
    assert r.headers["soapaction"] == f'"{TNS}/GetEmployees"' and r.headers["content-type"].startswith("text/xml")
    vals = {c.tag.split("}")[1]: (c.text, [g.text for g in c]) for c in op}
    assert vals["dept"][0] == "R&D <x>" and vals["filter"][1] == ["true"] and [c.text for c in op if c.tag.endswith("ids")] == ["1", "2"]
    assert b"R&amp;D &lt;x&gt;" in r.body  # escaped on the wire
    s12 = srv(lambda r: (200, {}, employees([(1, "A", "X")]).replace(NS11, NS12)))
    soap(s12.base, soap_version="1.2").read("GetEmployees", batch_size=10, options={"action": "urn:get"}).__next__()
    r2 = s12.requests[0]
    assert "soapaction" not in r2.headers and r2.headers["content-type"] == 'application/soap+xml; charset=utf-8; action="urn:get"'
    assert req_xml(r2)[0].tag == f"{{{NS12}}}Envelope"


def test_element_names_cannot_inject_xml(srv):
    s = srv(lambda r: (200, {}, employees([])))
    for bad in ("a><evil/", "x y", "1abc", "a/b", ""):
        with pytest.raises(ConnectorError, match="valid XML element name"):
            soap(s.base).write("Op", [{bad: "v"}], idempotency_key="k", options={})
    with pytest.raises(ConnectorError, match="valid XML element name"):
        next(soap(s.base).read("Bad Op", batch_size=1))
    assert s.requests == []


def test_records_flatten_attributes_nested_and_repeated_elements(srv):
    s = srv(lambda r: (200, {}, employees([(1, "Ann", "Pune"), (2, "Bob", "Oslo")])))
    got = [r for b in soap(s.base).read("GetEmployees", batch_size=10, options={"result_path": "GetEmployeesResponse/Employee"}) for r in b.records]
    assert got[0] == {"attr_id": "1", "Name": "Ann", "Address_City": "Pune", "Phone": "1", "Phone_2": "2"}  # nothing overwritten
    auto = [r for b in soap(s.base).read("GetEmployees", batch_size=10) for r in b.records]  # no result_path: the wrapper's children
    assert [r["Name"] for r in auto] == ["Ann", "Bob"]
    sch = soap(s.base).discover_schema("GetEmployees", {"result_path": "GetEmployeesResponse/Employee"})
    assert {f.name: f.type for f in sch.fields}["attr_id"] == "integer" and "Address_City" in {f.name for f in sch.fields}


def test_faults_are_reported_as_faults_not_http_errors_and_are_not_retried(srv):
    f11 = envelope('<s:Fault xmlns:s="%s"><faultcode>s:Client</faultcode><faultstring>Bad dept password=hunter2</faultstring></s:Fault>' % NS11)
    s = srv(lambda r: (500, {}, f11))
    with pytest.raises(ConnectorError) as e:
        next(soap(s.base).read("GetEmployees", batch_size=1))
    assert e.value.code == "SOAP_FAULT" and "Bad dept" in str(e.value) and "hunter2" not in str(e.value) and not e.value.retryable
    f12 = envelope('<s:Fault><s:Code><s:Value>s:Sender</s:Value></s:Code><s:Reason><s:Text xml:lang="en">Nope</s:Text></s:Reason></s:Fault>', NS12)
    s2 = srv(lambda r: (400, {}, f12))
    with pytest.raises(ConnectorError, match="Nope"):
        next(soap(s2.base, soap_version="1.2").read("X", batch_size=1))
    assert len(s.requests) == 1  # a business fault is permanent: no replay


def test_http_503_is_retried_and_garbage_or_non_xml_is_rejected(srv):
    n = {"c": 0}
    s = srv(lambda r: (503, {}, "") if (n.__setitem__("c", n["c"] + 1) or n["c"] == 1) else (200, {}, employees([(1, "A", "X")])))
    c = soap(s.base)
    assert next(c.read("GetEmployees", batch_size=1)).records and len(s.requests) == 2 and len(c.sleeps) == 1
    for body in ("not xml at all", "<a><b></a>", envelope("<x/>").replace("Body", "Nope")):
        with pytest.raises(ConnectorError) as e:
            next(soap(srv(lambda r, b=body: (200, {}, b)).base).read("X", batch_size=1))
        assert e.value.code == "BAD_RESPONSE"


XXE = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><s:Envelope xmlns:s="%s"><s:Body><R>&xxe;</R></s:Body></s:Envelope>' % NS11
BOMB = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "lol"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">]>'
        '<s:Envelope xmlns:s="%s"><s:Body><R>&c;</R></s:Body></s:Envelope>' % NS11)


@pytest.mark.parametrize("payload", [XXE, BOMB, '<!DOCTYPE x SYSTEM "http://127.0.0.1:1/evil.dtd"><a/>'])
def test_xml_attacks_in_responses_are_refused_before_any_expansion(srv, payload):
    s = srv(lambda r: (200, {}, payload))
    with pytest.raises(ConnectorError) as e:
        next(soap(s.base).read("X", batch_size=1))
    assert e.value.code == "BAD_RESPONSE" and "DTD" in str(e.value) and "root:" not in str(e.value)


def test_ws_security_username_token_text_and_digest(srv):
    s = srv(lambda r: (200, {}, employees([(1, "A", "X")])))
    soap(s.base, wss_username="svc", wss_password="pw1").read("Op", batch_size=1).__next__()
    sec = [e for e in ET.fromstring(s.requests[0].body).iter() if e.tag.endswith("UsernameToken")][0]
    kids = {k.tag.split("}")[1]: k for k in sec}
    assert kids["Username"].text == "svc" and kids["Password"].text == "pw1" and kids["Password"].get("Type").endswith("PasswordText")
    soap(s.base, wss_username="svc", wss_password="pw1", wss_password_type="digest").read("Op", batch_size=1).__next__()
    tok = [e for e in ET.fromstring(s.requests[1].body).iter() if e.tag.endswith("UsernameToken")][0]
    k = {x.tag.split("}")[1]: x for x in tok}
    expect = base64.b64encode(hashlib.sha1(base64.b64decode(k["Nonce"].text) + k["Created"].text.encode() + b"pw1").digest()).decode()  # noqa: S324
    assert k["Password"].text == expect and k["Password"].get("Type").endswith("PasswordDigest") and "pw1" not in s.requests[1].body.decode()
    nonces = {[e for e in ET.fromstring(r.body).iter() if e.tag.endswith("Nonce")][0].text for r in [s.requests[1]]}
    soap(s.base, wss_username="svc", wss_password="pw1", wss_password_type="digest").read("Op", batch_size=1).__next__()
    assert nonces.isdisjoint({[e for e in ET.fromstring(s.requests[2].body).iter() if e.tag.endswith("Nonce")][0].text})  # fresh nonce per call


def test_http_auth_and_validation(srv):
    s = srv(lambda r: (200, {}, employees([(1, "A", "X")])) if r.headers.get("authorization") == "Basic dTpw" else (401, {}, ""))
    assert next(soap(s.base, auth_type="basic", username="u", password="p").read("Op", batch_size=1)).records
    with pytest.raises(ConnectorError) as e:
        next(soap(s.base, auth_type="basic", username="u", password="WRONG").read("Op", batch_size=1))
    assert e.value.code == "AUTH_FAILED" and "WRONG" not in str(e.value)
    v = lambda **o: SoapConnector(ConnectionConfig(connector_type="soap", settings={"endpoint_url": "https://x.test", **o})).validate_config(  # noqa: E731
        ConnectionConfig(connector_type="soap", settings={"endpoint_url": "https://x.test", **o}))
    assert v() == [] and any("soap_version" in p for p in v(soap_version="2.0")) and any("both required" in p for p in v(wss_username="u"))
    assert any("absolute URL" in p for p in v(endpoint_url="nope")) and any("embedded" in p for p in v(endpoint_url="https://u:p@x.test"))


def test_pagination_offset_page_and_token(srv):
    items = [(i, f"n{i}", "c") for i in range(1, 8)]

    def h(r):
        p = {c.tag.split("}")[1]: c.text for c in req_xml(r)[2]}
        if "offset" in p:
            o, l = int(p["offset"]), int(p["limit"]); return 200, {}, employees(items[o:o + l])
        if "page" in p:
            pg, sz = int(p["page"]), int(p["pageSize"]); return 200, {}, employees(items[(pg - 1) * sz:pg * sz])
        t = int(p.get("token") or 0)
        nxt = f"<next>{t + 3}</next>" if t + 3 < 7 else ""
        return 200, {}, envelope(f'<R xmlns="{TNS}">' + "".join(f"<Employee><Name>n{i}</Name></Employee>" for i, _, _ in items[t:t + 3]) + nxt + "</R>")
    s = srv(h)
    for pg in ({"type": "offset"}, {"type": "page"}):
        got = [r for b in soap(s.base).read("Op", batch_size=100, options={"page_size": 3, "pagination": pg, "result_path": "GetEmployeesResponse/Employee"}) for r in b.records]
        assert len(got) == 7, pg
    got = [r for b in soap(s.base).read("Op", batch_size=100, options={"result_path": "R/Employee", "pagination": {"type": "token", "next_token_path": "R/next"}}) for r in b.records]
    assert [r["Name"] for r in got] == [f"n{i}" for i in range(1, 8)]


def test_writes_one_call_per_record_with_record_wrapper_and_partial_write_rules(srv):
    ok = envelope(f'<AddResponse xmlns="{TNS}"><Id>1</Id></AddResponse>')
    s = srv(lambda r: (200, {}, ok))
    res = soap(s.base).write("AddEmployee", [{"name": "A", "age": 3}, {"name": "B", "age": 4}], idempotency_key="k", options={"record_param": "employee", "params": {"tenant": "t1"}})
    assert res.written == 2
    op = req_xml(s.requests[0])[2]
    d = {c.tag.split("}")[1]: c for c in op}
    assert d["tenant"].text == "t1" and [g.text for g in d["employee"]] == ["A", "3"]
    flaky = srv(lambda r: (200, {}, ok) if len(flaky.requests) < 3 else (500, {}, ""))
    with pytest.raises(ConnectorError) as e:
        soap(flaky.base, max_retries=0).write("Add", [{"n": i} for i in range(4)], idempotency_key="k", options={})
    assert e.value.code == "PARTIAL_WRITE" and "2 of 4" in str(e.value) and not e.value.retryable
    seen = {}

    def idem(r):
        k = r.headers["x-idem"]; seen[k] = seen.get(k, 0) + 1
        return (503, {}, "") if (k.endswith(":1") and seen[k] == 1) else (200, {}, ok)  # 503 = transient; a bare 500 may be a Fault
    ok_srv = srv(idem)
    assert soap(ok_srv.base).write("Add", [{"n": i} for i in range(3)], idempotency_key="run:t:0", options={"idempotency_header": "X-Idem"}).written == 3
    assert seen == {"run:t:0:0": 1, "run:t:0:1": 2, "run:t:0:2": 1}


WSDL = f"""<?xml version="1.0"?><wsdl:definitions xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/" xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/" targetNamespace="{TNS}">
<wsdl:portType name="HR"><wsdl:operation name="GetEmployees"/><wsdl:operation name="AddEmployee"/></wsdl:portType>
<wsdl:binding name="HRB" type="HR"><wsdl:operation name="GetEmployees"><soap:operation soapAction="{TNS}/GetEmployees"/></wsdl:operation></wsdl:binding></wsdl:definitions>"""


def test_wsdl_lists_operations_and_is_parsed_safely(srv):
    s = srv(lambda r: (200, {}, WSDL) if r.path == "/svc?wsdl" or r.path == "/wsdl" else (200, {}, ""))
    c = soap(s.base + "/svc", wsdl_url=s.base + "/wsdl")
    ops = c.list_operations()
    assert [(o["name"], o["action"], o["namespace"]) for o in ops] == [("AddEmployee", None, TNS), ("GetEmployees", f"{TNS}/GetEmployees", TNS)]
    assert [o["name"] for o in c.get_metadata()["operations"]] == ["AddEmployee", "GetEmployees"]
    c.test_connection()
    evil = srv(lambda r: (200, {}, XXE))
    with pytest.raises(ConnectorError, match="WSDL"):
        soap(evil.base, wsdl_url=evil.base + "/w").list_operations()
    with pytest.raises(ConnectorError, match="wsdl_url"):
        soap(s.base).list_operations()


def test_test_connection_without_wsdl(srv):
    soap(srv(lambda r: (405, {}, "")).base).test_connection()  # a bare GET commonly returns 405: reachable
    with pytest.raises(ConnectorError) as e:
        soap(srv(lambda r: (401, {}, "")).base).test_connection()
    assert e.value.code == "AUTH_FAILED"
    with pytest.raises(ConnectorError):
        soap(srv(lambda r: (503, {}, "")).base, max_retries=0).test_connection()


def test_egress_policy_applies_to_soap_endpoints_and_wsdls(srv):
    set_policy_for_tests(EgressPolicy())
    s = srv()
    with pytest.raises(ConnectorError) as e:
        next(soap(s.base).read("X", batch_size=1))
    assert e.value.code == "EGRESS_DENIED" and s.requests == []
    with pytest.raises(ConnectorError) as e2:
        soap("https://example.com/svc", wsdl_url="http://169.254.169.254/wsdl").list_operations()
    assert e2.value.code == "EGRESS_DENIED"
    caps = SoapConnector.capabilities()
    assert caps.can_read and caps.can_write and "ws_security_usernametoken" in caps.auth_methods

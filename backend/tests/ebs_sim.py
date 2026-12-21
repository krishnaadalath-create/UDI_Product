"""A local simulator of the Oracle E-Business Suite ISG REST surface UDI talks to.

IMPORTANT: this is the authors' MODEL of Oracle's documented ISG REST conventions (and of a customer-deployed concurrent-request wrapper), not Oracle EBS. A passing test
proves the connector behaves correctly against this model; it does not prove the model matches a real EBS instance. The action catalogue exists so that differences
found on a real instance can be fixed by configuration."""
import base64
import re

from api_fake import FakeApi


class EbsSim:
    def __init__(self, user="apps_svc", password="pw"):
        self.user, self.password = user, password
        self.requests: list = []
        self.orders = [{"ORDER_ID": i, "CUSTOMER": f"Cust {i}", "AMOUNT": i * 10.5, "@xmlns": "x", "SHIP": {"CITY": f"City{i}"}} for i in range(1, 8)]
        self.created: list[dict] = []
        self.headers_seen: list[dict] = []
        self.fail_create: dict[int, str] = {}        # ORDER_ID -> message: X_RETURN_STATUS=E inside a 200
        self.create_http: list = []                   # queue of ("reject", status) | ("accept_then_fail", status)
        self.jobs: dict[str, dict] = {}
        self.submissions: list[dict] = []
        self.submit_http: list = []                   # queue like create_http, for submit_request
        self.status_http: list = []                   # queue of HTTP statuses for get_request_status
        self.plan = [("P", "I"), ("R", "R"), ("C", "C")]
        self.polls = 0
        self.next_id = 5000
        self.srv = FakeApi(self._handle)
        self.base = self.srv.base

    def close(self):
        self.srv.close()

    def _auth_ok(self, r):
        return r.headers.get("authorization", "") == "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()

    def _handle(self, r):
        self.requests.append(r)
        if not self._auth_ok(r):
            return 401, {}, {"error": "Unauthorized"}
        if r.path == "/webservices/rest/" and r.method == "GET":
            return 200, {}, {"services": []}
        m = re.match(r"^/webservices/rest/([^/]+)/([^/]+)/$", r.path)
        if not m or r.method != "POST":
            return 404, {}, {"error": "Not Found"}
        service, op = m.groups()
        b = r.json()
        key = f"{op}_Input" if service != "XX_REQ" else {"submit_request": "SUBMIT_REQUEST_Input", "get_request_status": "GET_REQUEST_STATUS_Input"}.get(op)
        env = b.get(key)
        if env is None:
            return 400, {}, {"error": f"expected envelope {key}", "got": list(b)}
        hdr, inp = env.get("RESTHeader") or {}, env.get("InputParameters") or {}
        self.headers_seen.append(hdr)
        if service == "XX_ORDERS" and op == "get_orders":
            return self._get_orders(inp)
        if service == "XX_ORDERS" and op == "get_one":
            return 200, {}, {"OutputParameters": {"@xmlns": "x", "X_ORDER": self.orders[0]}}
        if service == "XX_ORDERS" and op == "create_order":
            return self._create(inp)
        if service == "XX_ORDERS" and op == "create_many":
            return self._create_many(inp)
        if service == "XX_REQ" and op == "submit_request":
            return self._submit(inp)
        if service == "XX_REQ" and op == "get_request_status":
            return self._status(inp)
        return 404, {}, {"error": "unknown service"}

    def _get_orders(self, inp):
        rows = self.orders
        if "P_OFFSET" in inp:
            rows = rows[int(inp["P_OFFSET"]):int(inp["P_OFFSET"]) + int(inp["P_LIMIT"])]
        return 200, {}, {"OutputParameters": {"@xmlns": "x", "X_RETURN_STATUS": "S", "X_ITEMS": {"X_ITEMS_ITEM": rows}}}

    def _fail_mode(self, queue):
        return queue.pop(0) if queue else None

    def _create(self, inp):
        f = self._fail_mode(self.create_http)
        if f and f[0] == "reject":
            return f[1], {}, {"error": "rejected"}
        if f and f[0] == "accept_then_fail":
            self.created.append(inp)
            return f[1], {}, {"error": "gateway"}
        oid = inp.get("ORDER_ID") or (inp.get("P_ORDER") or {}).get("ORDER_ID")
        if oid in self.fail_create:
            return 200, {}, {"OutputParameters": {"X_RETURN_STATUS": "E", "X_MSG_DATA": self.fail_create[oid] + " SECRET-ROW-VALUE"}}
        self.created.append(inp)
        return 200, {}, {"OutputParameters": {"X_RETURN_STATUS": "S"}}

    def _create_many(self, inp):
        self.created.extend(inp["P_ORDERS"])
        return 200, {}, {"OutputParameters": {"X_RETURN_STATUS": "S"}}

    def _submit(self, inp):
        f = self._fail_mode(self.submit_http)
        if f and f[0] == "reject":
            return f[1], {}, {"error": "rejected"}
        self.next_id += 1
        rid = str(self.next_id)
        self.jobs[rid] = {"plan": list(self.plan), "i": 0, "in": inp}
        self.submissions.append({"id": rid, **inp})
        if f and f[0] == "accept_then_fail":
            return f[1], {}, {"error": "gateway"}
        if f and f[0] == "accept_no_id":
            return 200, {}, {"OutputParameters": {"X_RETURN_STATUS": "S"}}
        return 200, {}, {"OutputParameters": {"X_RETURN_STATUS": "S", "X_REQUEST_ID": int(rid)}}

    def _status(self, inp):
        self.polls += 1
        if self.status_http:
            return self.status_http.pop(0), {}, {"error": "busy"}
        j = self.jobs.get(str(inp["P_REQUEST_ID"]))
        if not j:
            return 200, {}, {"OutputParameters": {"X_RETURN_STATUS": "E", "X_MSG_DATA": "no such request"}}
        ph, st = j["plan"][min(j["i"], len(j["plan"]) - 1)]
        j["i"] += 1
        return 200, {}, {"OutputParameters": {"X_PHASE_CODE": ph, "X_STATUS_CODE": st, "X_COMPLETION_TEXT": "Normal completion" if st == "C" else f"status {st} ROW-DATA-LEAK"}}

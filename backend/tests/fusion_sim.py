"""A local simulator of the Oracle Fusion surfaces UDI talks to.

IMPORTANT: this is the authors' MODEL of Oracle's documented APIs, not Oracle. A passing test proves the connector behaves
correctly against this model; it does not prove the model matches a real Fusion pod. The action catalogue exists so that
differences found on a real pod can be fixed by configuration."""
import base64
import io
import json
import re
import zipfile
from urllib.parse import parse_qs, unquote, urlsplit

from api_fake import FakeApi

V = "11.13.18.05"
ERP = f"/fscmRestApi/resources/{V}/erpintegrations"
HCM = f"/hcmRestApi/resources/{V}"
PUBLIC_NS = "http://xmlns.oracle.com/oxp/service/PublicReportService"


class FusionSim:
    def __init__(self, user="svc", password="pw", token=None):
        self.user, self.password, self.token = user, password, token
        self.docs: dict[str, dict] = {}
        self.jobs: dict[str, dict] = {}
        self.submissions: list[dict] = []   # every accepted import/ess/hdl submission
        self.requests: list = []
        self.polls = 0
        self.next_id = 1000
        self.plan = lambda sub: (["WAIT", "RUNNING", "SUCCEEDED"], "Job log\nImported 3 rows\nCompleted\n")  # (statuses, log)
        self.fail_submit: list = []          # queue of ("reject", status) | ("accept_then_fail", status)
        self.workers = [{"PersonId": i, "PersonNumber": f"P{i:03d}", "DisplayName": f"Worker {i}", "Dept": {"Name": f"D{i % 2}"}} for i in range(1, 8)]
        self.created: list[dict] = []
        self.create_headers: list[dict] = []
        self.reports: dict[str, tuple[str, str]] = {}   # path -> (format, content text)
        self.hdl_messages: list[str] = []
        self.hdl_plan = (["IN_PROGRESS", "COMPLETED"], )
        self.srv = FakeApi(self._handle)
        self.base = self.srv.base

    def close(self):
        self.srv.close()

    # ---------------------------------------------------------------- helpers
    def _auth_ok(self, r) -> bool:
        a = r.headers.get("authorization", "")
        if self.token and a == f"Bearer {self.token}":
            return True
        return a == "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()

    def _new(self) -> str:
        self.next_id += 1
        return str(self.next_id)

    def _make_job(self, sub: dict) -> str:
        jid = self._new()
        statuses, log = self.plan(sub)
        self.jobs[jid] = {"statuses": list(statuses), "log": log, "i": 0, "sub": sub}
        sub["job_id"] = jid
        self.submissions.append(sub)
        return jid

    # ---------------------------------------------------------------- dispatcher
    PLANS = {"ok": (["WAIT", "RUNNING", "SUCCEEDED"], "Job log\nImported rows\nCompleted\n"),
             "slow": (["RUNNING"] * 5 + ["SUCCEEDED"], "Job log\nCompleted\n"),
             "error": (["RUNNING", "ERROR"], "start\nERROR: row 2 rejected: supplier ACME-LTD not found\nORA-01400: cannot insert NULL into INVOICE_NUM\nend\n")}

    def _handle(self, r):
        if r.path.startswith("/__ctl/"):  # test control channel (unauthenticated, local only)
            what = r.path.split("/")[2:]
            if what[0] == "plan":
                self.plan = lambda sub, p=self.PLANS[what[1]]: p
            return 200, {}, {"submissions": len(self.submissions), "polls": self.polls}
        self.requests.append(r)
        if r.path == "/oauth/token":
            return 200, {}, {"access_token": self.token or "t0k", "expires_in": 3600}
        if not self._auth_ok(r):
            return 401, {}, {"title": "Unauthorized", "status": 401}
        if r.path.startswith("/xmlpserver/"):
            return self._bip(r)
        if r.path == ERP and r.method == "POST":
            return self._erp_post(r)
        if r.path == ERP and r.method == "GET":
            return self._erp_get(r)
        if r.path == f"/fscmRestApi/resources/{V}/" or r.path == f"/fscmRestApi/resources/{V}":
            return 200, {}, {"items": []}
        if r.path == f"{HCM}/workers":
            return self._workers(r)
        if r.path == f"{HCM}/dataLoadDataSets" and r.method == "POST":
            return self._hdl_submit(r)
        m = re.match(rf"^{re.escape(HCM)}/dataLoadDataSets/(\d+)(/child/messages)?$", r.path)
        if m:
            return self._hdl_get(m.group(1), bool(m.group(2)))
        return 404, {}, {"title": "Not Found", "status": 404}

    # ---------------------------------------------------------------- ERP integrations
    def _erp_post(self, r):
        b = r.json()
        op = b.get("OperationName")
        if self.fail_submit and op in ("importBulkData", "submitESSJobRequest"):
            mode, status = self.fail_submit.pop(0)
            if mode == "reject":
                return status, {}, {"title": "Rejected", "status": status, "detail": "SECRET-DETAIL-VALUE"}
            if mode == "accept_then_fail":   # the job IS created, but the caller never learns it
                self._accept(op, b)
                return status, {}, {"title": "Gateway problem", "status": status}
            if mode == "accept_no_id":
                self._accept(op, b)
                return 200, {}, {"OperationName": op}
        if op == "uploadFileToUCM":
            did = self._new()
            raw = base64.b64decode(b["DocumentContent"])
            self.docs[did] = {"file_name": b["FileName"], "account": b["DocumentAccount"], "bytes": raw}
            return 200, {}, {"DocumentId": did, "OperationName": op}
        if op in ("importBulkData", "submitESSJobRequest"):
            jid = self._accept(op, b)
            return 200, {}, {"ReqstId": jid, "OperationName": op}
        return 400, {}, {"title": "Bad Request", "status": 400, "detail": f"unknown operation {op}"}

    def _accept(self, op, b) -> str:
        sub = {"op": op, "body": {k: v for k, v in b.items() if k != "DocumentContent"}}
        if op == "importBulkData":
            raw = base64.b64decode(b["DocumentContent"])
            sub["zip"] = raw
            sub["files"] = zipfile.ZipFile(io.BytesIO(raw)).namelist()
            sub["file_name"], sub["account"], sub["job_name"] = b["FileName"], b["DocumentAccount"], b["JobName"]
            sub["parameter_list"], sub["job_options"] = b.get("ParameterList"), b.get("JobOptions")
        return self._make_job(sub)

    def _erp_get(self, r):
        finder = r.query.get("finder", "")
        m = re.match(r"ESSJobStatusRF;requestId=(\d+)$", finder)
        if m:
            self.polls += 1
            j = self.jobs.get(m.group(1))
            if not j:
                return 200, {}, {"items": [], "count": 0, "hasMore": False}
            st = j["statuses"][min(j["i"], len(j["statuses"]) - 1)]
            j["i"] += 1
            return 200, {}, {"items": [{"ReqstId": m.group(1), "RequestStatus": st}], "count": 1, "hasMore": False}
        m = re.match(r"ESSExecutionDetailsRF;requestId=(\d+),fileType=(\w+)$", finder)
        if m:
            j = self.jobs.get(m.group(1))
            if not j:
                return 404, {}, {"title": "Not Found"}
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(f"{m.group(1)}.log", j["log"])
            return 200, {}, {"items": [{"DocumentContent": base64.b64encode(buf.getvalue()).decode()}], "count": 1, "hasMore": False}
        return 400, {}, {"title": "Bad finder", "status": 400}

    # ---------------------------------------------------------------- REST resources
    def _workers(self, r):
        if r.method == "POST":
            body = r.json()
            self.created.append(body)
            self.create_headers.append(r.headers)
            return 201, {}, {**body, "PersonId": 1000 + len(self.created)}
        off, lim = int(r.query.get("offset", 0)), int(r.query.get("limit", 25))
        rows = self.workers
        if r.query.get("q"):
            m = re.match(r"Dept\.Name=(\w+)", r.query["q"])
            if m:
                rows = [w for w in rows if w["Dept"]["Name"] == m.group(1)]
        page = rows[off:off + lim]
        return 200, {}, {"items": page, "count": len(page), "hasMore": off + lim < len(rows), "offset": off, "limit": lim}

    # ---------------------------------------------------------------- HDL
    def _hdl_submit(self, r):
        b = r.json()
        doc = self.docs.get(str(b.get("contentId")))
        if not doc:
            return 400, {}, {"title": "Bad Request", "detail": "unknown contentId"}
        did = self._new()
        statuses = list(self.hdl_plan[0])
        sub = {"op": "hdl", "content_id": b["contentId"], "file_name": doc["file_name"], "account": doc["account"], "zip": doc["bytes"],
               "files": zipfile.ZipFile(io.BytesIO(doc["bytes"])).namelist(), "body": b}
        self.jobs[did] = {"statuses": statuses, "log": "", "i": 0, "sub": sub}
        sub["job_id"] = did
        self.submissions.append(sub)
        return 201, {}, {"DataSetId": did}

    def _hdl_get(self, did, messages):
        j = self.jobs.get(did)
        if not j:
            return 404, {}, {"title": "Not Found"}
        if messages:
            return 200, {}, {"items": [{"MessageText": m} for m in self.hdl_messages]}
        st = j["statuses"][min(j["i"], len(j["statuses"]) - 1)]
        j["i"] += 1
        return 200, {}, {"DataSetId": did, "DataSetStatusCode": st}

    # ---------------------------------------------------------------- BI Publisher (SOAP)
    def _bip(self, r):
        body = r.body.decode()
        m = re.search(r"<(?:\w+:)?reportAbsolutePath>([^<]*)</", body)
        path = unquote(m.group(1)) if m else ""
        self.last_report_request = body
        if path not in self.reports:
            fault = '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><soap:Fault><faultcode>soap:Server</faultcode><faultstring>report not found</faultstring></soap:Fault></soap:Body></soap:Envelope>'
            return 500, {}, fault
        fmt, content = self.reports[path]
        b64 = base64.b64encode(content.encode()).decode()
        return 200, {}, (f'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><runReportResponse xmlns="{PUBLIC_NS}">'
                         f'<runReportReturn><reportBytes>{b64}</reportBytes><reportContentType>text/{fmt}</reportContentType></runReportReturn></runReportResponse></soap:Body></soap:Envelope>')

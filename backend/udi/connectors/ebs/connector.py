"""Oracle E-Business Suite (EBS) connector, built on Integrated SOA Gateway (ISG) REST services. See docs/ORACLE_EBS.md. UNVERIFIED against a live EBS instance.

  Objects
    isg:<service>/<operation>      read  : call a REST-enabled PL/SQL/service operation and turn its output collection into records
                                   write : call an operation with the records (one call per record, or one per chunk with `batch_param`)
    request:<APPLICATION>.<PROGRAM> write : submit ONE concurrent request after all data is staged, then poll it to completion (records are not part of it)

Typical EBS pattern (open interface): load the interface table (a `database` connection), then run the import program (`request:`) - as two flows, because a flow
has no ordering between its targets. Nothing here writes to EBS tables directly.

Connection settings: base_url, auth_type (basic|bearer|oauth2_client_credentials|api_key) + credentials (secrets), responsibility / resp_application /
security_group / nls_language / org_id (the ISG RESTHeader), request_service (alias of the concurrent-request wrapper), catalog_overrides (JSON), test_path,
timeout/retry/rate settings."""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Iterator, Optional

from udi.artifacts import get_store
from udi.connectors.ebs.catalog import Catalog, CatalogError, LATEST, render
from udi.connectors.fusion.client import FusionClient, is_definitive_rejection
from udi.connectors.http_common import Auth, SafeHttp, dig
from udi.connectors.rest_connector import _b, _n
from udi.notifications.safety import redact
from udi.sdk import Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema, RecordBatch, WriteResult

_NAME = re.compile(r"^[A-Za-z0-9_$.\-]{1,128}$")
_OBJ = re.compile(r"^(isg|request):(.*)$")
_SEG = re.compile(r"[^A-Za-z0-9_.\-]")
_CTL = re.compile(r"[\x00-\x1f\x7f]")


def parse_object(name: str) -> tuple[str, str, str]:
    """-> (kind, service|application, operation|program)."""
    m = _OBJ.match(str(name).strip())
    if not m:
        raise ConnectorError("object must be isg:<service>/<operation> or request:<APPLICATION>.<PROGRAM>", "INVALID_CONFIG")
    kind, rest = m.groups()
    sep = "/" if kind == "isg" else "."
    if rest.count(sep) != 1:
        raise ConnectorError(f"{kind}: objects look like {'isg:<service>/<operation>' if kind == 'isg' else 'request:<APPLICATION>.<PROGRAM>'}", "INVALID_CONFIG")
    a, b = rest.split(sep)
    if not _NAME.match(a) or not _NAME.match(b):
        raise ConnectorError("names may contain letters, digits and _ $ . - only", "INVALID_CONFIG")
    return kind, a, b


class EbsClient(FusionClient):
    """FusionClient's transport, error mapping and `ok`/`json_of` helpers with the EBS catalogue and the ISG envelope."""

    def __init__(self, settings: dict):  # deliberately not calling FusionClient.__init__: different catalogue, same attributes
        s = self.s = dict(settings)
        self.base = str(s.get("base_url", "")).rstrip("/")
        self.api_version = ""
        self.http = SafeHttp(timeout=_n(s.get("timeout_seconds"), 60), verify=(s["ca_bundle"] if s.get("ca_bundle") else _b(s.get("verify_tls"), True)),
                             max_response_bytes=int(_n(s.get("max_response_mb"), 50) * 1_000_000), rate_per_second=_n(s.get("rate_limit_per_second"), 0),
                             max_retries=int(_n(s.get("max_retries"), 3)))
        self.auth = Auth(s, self.http)
        self.error_detail = _b(s.get("error_detail"), False)
        try:
            overrides = json.loads(s["catalog_overrides"]) if s.get("catalog_overrides") else {}
            if not isinstance(overrides, dict):
                raise ValueError("must be a JSON object")
            self.catalog = Catalog(str(s.get("catalog_version") or LATEST), overrides)
        except (ValueError, CatalogError) as e:
            raise ConnectorError(f"catalog configuration is invalid: {e}", "INVALID_CONFIG") from e

    def rest_header(self) -> dict:
        s = self.s
        h = {"SecurityGroup": s.get("security_group") or "STANDARD", "NLSLanguage": s.get("nls_language") or "AMERICAN"}
        for k, key in (("responsibility", "Responsibility"), ("resp_application", "RespApplication"), ("org_id", "Org_Id")):
            if s.get(k):
                h[key] = str(s[k])
        return h

    def vars(self, **extra: Any) -> dict:
        return {"rest_header": self.rest_header(), "request_service": self.s.get("request_service") or "", **extra}

    def call(self, code: str, variables: dict, *, retry_non_idempotent: bool = False):
        try:
            a = self.catalog.action(code)
            v = self.vars(**variables)
            path = render(a["path"], v, encode=True)
            body = render(a["body"], v) if a.get("body") is not None else None
            if body is not None and a.get("envelope"):
                body = {render(a["envelope"], v): body}
        except CatalogError as e:
            raise ConnectorError(f"action {code}: {e}", "CATALOG_ERROR") from e
        for attempt in range(2):
            h, p = {"Accept": "application/json"}, {}
            self.auth.apply(h, p)
            r = self.http.request(a["method"], self.base + path, headers=h, params=p, json=body, retry_non_idempotent=retry_non_idempotent)
            if r.status == 401 and self.auth.kind == "oauth2_client_credentials" and attempt == 0:
                self.auth.invalidate()
                continue
            break
        return r

    def check_output(self, code: str, body: Any, what: str) -> Any:
        """Apply the action's status convention to an HTTP-200 answer. Returns the body. EBS APIs report business failure INSIDE a 200."""
        resp = self.catalog.action(code).get("response") or {}
        sp = resp.get("status_path")
        if sp:
            st = dig(body, sp)
            if st is not None and str(st) not in [str(x) for x in (resp.get("ok_values") or ["S"])]:
                msg = dig(body, resp["message_path"]) if resp.get("message_path") else None
                raise ConnectorError(f"{what}: EBS reported status {redact(str(st), 20)}" + (f" ({redact(str(msg), 200)})" if msg else ""), "EBS_API_ERROR", False)
        return body


def _flat(v: Any, prefix: str, out: dict) -> None:
    if isinstance(v, dict):
        for k, x in v.items():
            if not str(k).startswith("@"):  # ISG's @xmlns annotations are not data
                _flat(x, f"{prefix}.{k}" if prefix else str(k), out)
    elif isinstance(v, list):
        out[prefix] = json.dumps(v, default=str)  # a repeated structure inside a record stays a JSON string rather than silently dropping rows
    else:
        out[prefix] = v


def records_of(value: Any, flatten: bool) -> list[dict]:
    """An ISG answer is {'X_RETURN_STATUS': 'S', 'X_ITEMS': {'X_ITEMS_ITEM': [...]}} (or a single object when there is one row). Descend into the ONLY structured
    value (ignoring scalar siblings such as the status and message fields); if there are several structured values the choice is ambiguous and `records_path`
    must name one (we never guess which collection is the data)."""
    for _ in range(4):
        if isinstance(value, dict):
            data = {k: x for k, x in value.items() if not str(k).startswith("@")}
            structured = [x for x in data.values() if isinstance(x, (dict, list))]
            scalars = [k for k, x in data.items() if not isinstance(x, (dict, list))]
            wrapper = all(str(k).upper().startswith("X_") for k in scalars)  # only EBS output-parameter fields (status, message) beside it: not data
            if len(structured) > 1 and wrapper:
                raise ConnectorError("the answer holds several collections; set the option records_path to the one that is the data (e.g. OutputParameters.X_ITEMS.X_ITEMS_ITEM)", "INVALID_CONFIG", False)
            if len(structured) == 1 and (wrapper or isinstance(structured[0], list)):
                value = structured[0]
                continue
        break
    rows = value if isinstance(value, list) else ([] if value in (None, "") else [value])
    out: list[dict] = []
    for r in rows:
        if isinstance(r, dict):
            if flatten:
                d: dict = {}
                _flat(r, "", d)
                out.append(d)
            else:
                out.append({k: x for k, x in r.items() if not str(k).startswith("@")})
        else:
            out.append({"value": r})
    return out


class EbsConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        self.s = dict(config.settings)
        self._client: EbsClient | None = None

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="ebs", can_read=True, can_write=True, schema_discovery=True, pagination=True, bulk=False, idempotency=True, async_jobs=True,
                            auth_methods=["basic", "bearer", "oauth2_client_credentials", "api_key"], secure_agent_compatible=True)

    @property
    def client(self) -> EbsClient:
        if self._client is None:
            self._client = EbsClient(self.s)
        return self._client

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        s, probs = config.settings, []
        base = str(s.get("base_url", ""))
        if not base.startswith(("https://", "http://")) or "@" in base.split("//", 1)[-1].split("/", 1)[0]:
            probs.append("base_url must be an absolute URL without credentials, e.g. https://ebs.example.com:4443")
        if (s.get("auth_type") or "none") == "none":
            probs.append("EBS requires authentication: set auth_type to basic, bearer, oauth2_client_credentials or api_key")
        if s.get("request_service") and not _NAME.match(str(s["request_service"])):
            probs.append("request_service may contain letters, digits and _ $ . - only")
        if s.get("org_id") and not str(s["org_id"]).isdigit():
            probs.append("org_id must be a number")
        for k in ("responsibility", "resp_application", "security_group", "nls_language"):
            if s.get(k) and _CTL.search(str(s[k])):
                probs.append(f"{k} must not contain control characters")
        try:
            c = EbsClient(dict(s))
            probs += c.auth.validate()
            c.close()
        except ConnectorError as e:
            probs.append(str(e))
        return probs

    def close(self) -> None:
        if self._client:
            self._client.close()

    def test_connection(self) -> None:
        """EBS has no standard ping. GET test_path (default /webservices/rest/): 401/403 = credentials rejected; any other 2xx/3xx/404/405 proves the host, TLS and the
        listener answer. Set test_path to a real service WSDL/URL for a stronger check."""
        h, p = {"Accept": "application/json"}, {}
        self.client.auth.apply(h, p)
        r = self.client.http.request("GET", self.client.base + str(self.s.get("test_path") or "/webservices/rest/"), headers=h, params=p)
        if r.status in (401, 403):
            raise self.client.error(r, "connection test")
        if r.status >= 500 or r.status == 429:
            raise self.client.error(r, "connection test")

    def get_metadata(self) -> dict:
        return {**super().get_metadata(), **self.client.catalog.describe()}

    # ------------------------------------------------------------------ ISG calls
    def _isg(self, service: str, operation: str, inp: dict, *, replay_safe: bool) -> Any:
        c = self.client
        r = c.call("isg.call", {"service": service, "operation": operation, "input": inp}, retry_non_idempotent=replay_safe)
        c.ok("isg.call", r, f"call {service}/{operation}")
        return c.check_output("isg.call", c.json_of(r, f"call {service}/{operation}"), f"call {service}/{operation}")

    # ------------------------------------------------------------------ read
    def read(self, object_name, *, batch_size, cursor=None, options=None) -> Iterator[RecordBatch]:
        kind, service, op = parse_object(object_name)
        if kind != "isg":
            raise ConnectorError("request: objects can only be written", "UNSUPPORTED")
        o = dict(options or {})
        inp = dict(o.get("input") or {})
        out_path = o.get("records_path") or self.client.catalog.action("isg.call")["response"].get("output_path", "OutputParameters")
        flatten = _b(o.get("flatten"), True)
        pg = o.get("pagination") or {}
        skip = int(cursor or 0)
        if pg:
            if not pg.get("offset_param") or not pg.get("limit_param"):
                raise ConnectorError("pagination needs offset_param and limit_param (the operation's own parameter names)", "INVALID_CONFIG")
            size, offset, sent = int(o.get("page_size") or 100), skip, 0
            for _ in range(int(pg.get("max_pages") or 100000)):
                body = self._isg(service, op, {**inp, pg["offset_param"]: offset, pg["limit_param"]: size}, replay_safe=True)
                rows = records_of(dig(body, out_path), flatten)
                for i in range(0, len(rows), max(1, batch_size)):
                    part = rows[i:i + batch_size]
                    sent += len(part)
                    yield RecordBatch(records=part, next_cursor=str(offset + i + len(part)))
                if len(rows) < size:
                    return
                offset += len(rows)
            return
        rows = records_of(dig(self._isg(service, op, inp, replay_safe=True), out_path), flatten)[skip:]
        for i in range(0, len(rows), max(1, batch_size)):
            part = rows[i:i + batch_size]
            yield RecordBatch(records=part, next_cursor=str(skip + i + len(part)) if i + batch_size < len(rows) else None)

    def discover_schema(self, object_name, options=None) -> ObjectSchema:
        kind, _, _ = parse_object(object_name)
        if kind != "isg":
            raise ConnectorError("request: objects have no record schema", "UNSUPPORTED")
        pg = dict((options or {}).get("pagination") or {})
        o = {**(options or {}), "page_size": 25, **({"pagination": {**pg, "max_pages": 1}} if pg else {})}
        rows: list[dict] = []
        for b in self.read(object_name, batch_size=100, options=o):
            rows = b.records
            break
        if not rows:
            raise ConnectorError("no records were returned to infer a schema from (check the operation's input and records_path)", "EMPTY")
        from udi.connectors.files_common import infer
        cols: list[str] = []
        for r in rows:
            cols += [c for c in r if c not in cols]
        return ObjectSchema(name=object_name, fields=[FieldSchema(name=c, type=infer([r.get(c) for r in rows])) for c in cols])

    # ------------------------------------------------------------------ write
    @staticmethod
    def _identity(key: str) -> tuple[str, str, int]:
        try:
            run, target, seq = str(key).rsplit(":", 2)
            return run, target, int(seq)
        except ValueError as e:
            raise ConnectorError("unexpected idempotency key format", "INVALID_CONFIG") from e

    @staticmethod
    def _base(run: str, target: str) -> str:
        return f"runs/{_SEG.sub('_', run)}/{_SEG.sub('_', target)}/ebs"

    def prepare_write(self, object_name: str) -> None:
        parse_object(object_name)

    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        kind, service, op = parse_object(object_name)
        o = dict(options or {})
        run, target, seq = self._identity(idempotency_key)
        if kind == "request":
            return WriteResult(written=len(records))  # a request target runs a program; the records are not part of it
        store, path = get_store(), f"{self._base(run, target)}/chunk-{seq:08d}.json"
        st = json.loads(store.get(path)) if store.exists(path) else {}
        if st.get("phase") == "done":
            return WriteResult(written=0, skipped_duplicate=True)
        done = int(st.get("done", 0))
        if st.get("phase") == "intent" and o.get("on_uncertain", "fail") != "resubmit":
            raise ConnectorError(f"UNCERTAIN WRITE: a previous attempt was calling {service}/{op} for record {done + 1} of this chunk when it was interrupted, and it is not known "
                                 "whether EBS applied it. Check the data in EBS. If it was NOT applied, re-run with on_uncertain=resubmit; if it was, do not.", "UNCERTAIN_SUBMISSION", False)
        static = dict(o.get("input") or {})
        if o.get("batch_param"):
            groups = [(len(records), {**static, o["batch_param"]: records})]
        else:
            rp = o.get("record_param")
            groups = [(1, {**static, **({rp: r} if rp else r)}) for r in records]
        applied = 0
        for i in range(done if not o.get("batch_param") else 0, len(groups)):
            n, inp = groups[i]
            self._mark(store, path, {"phase": "intent", "done": done})  # BEFORE the call: see docs/ORACLE_EBS.md
            try:
                self._isg(service, op, inp, replay_safe=False)
            except ConnectorError as e:
                if is_definitive_rejection(e) or e.code == "EBS_API_ERROR":  # the server said NO: nothing was applied for this call, safe to retry
                    self._mark(store, path, {"phase": "partial", "done": done})
                    raise ConnectorError(f"{e} (records applied before this one in the chunk: {done})", e.code, False) from e
                raise ConnectorError(f"UNCERTAIN WRITE: calling {service}/{op} failed in a way that does not show whether EBS applied it ({e.code}). "
                                     "Check the data in EBS before retrying.", "UNCERTAIN_SUBMISSION", False) from e
            done += n
            applied += n
            self._mark(store, path, {"phase": "partial", "done": done})
        self._mark(store, path, {"phase": "done", "done": done})
        return WriteResult(written=applied)

    @staticmethod
    def _mark(store, path: str, st: dict) -> None:
        store.put(path, json.dumps(st).encode())

    def reconcile(self, object_name: str, idempotency_key: str) -> Optional[bool]:
        kind, _, _ = parse_object(object_name)
        if kind != "isg":
            return None
        run, target, seq = self._identity(idempotency_key)
        store, path = get_store(), f"{self._base(run, target)}/chunk-{seq:08d}.json"
        if not store.exists(path):
            return False
        ph = json.loads(store.get(path)).get("phase")
        return True if ph == "done" else (None if ph == "intent" else False)

    # ------------------------------------------------------------------ concurrent request
    def finalize_write(self, object_name: str, *, options: dict | None = None) -> None:
        kind, app, prog = parse_object(object_name)
        if kind != "request":
            return
        o = dict(options or {})
        run, target = o.get("run_id"), o.get("target_id")
        if not run or not target:
            raise ConnectorError("this connector must be run by the execution engine (run_id/target_id missing)", "INVALID_CONFIG")
        if not self.s.get("request_service"):
            raise ConnectorError("set the connection setting request_service (the ISG alias of the concurrent-request wrapper) to submit requests", "INVALID_CONFIG", False)
        RequestRun(self.client, get_store(), self._base(str(run), str(target)), app, prog, o).execute()


class RequestRun:
    """Submit-once / poll-to-completion for ONE concurrent request, restartable at every step (same discipline as the Fusion load).
    Phases: (none) -> intent -> submitted -> completed. `intent` is written BEFORE the submit call; an interrupted or ambiguous submit is reported as
    UNCERTAIN_SUBMISSION (the operator checks View Requests in EBS) unless on_uncertain=resubmit; a definitive rejection withdraws the intent. `submitted` resumes by
    polling the SAME request id; `completed` re-reports the recorded outcome."""

    def __init__(self, client: EbsClient, store, base: str, app: str, prog: str, o: dict, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        self.c, self.store, self.base, self.app, self.prog, self.o, self.sleep, self.clock = client, store, base, app, prog, o, sleep, clock

    def _load(self, n: str) -> dict | None:
        p = f"{self.base}/request-{n}.json"
        return json.loads(self.store.get(p)) if self.store.exists(p) else None

    def _save(self, n: str, d: dict) -> None:
        self.store.put(f"{self.base}/request-{n}.json", json.dumps(d, sort_keys=True, indent=1, default=str).encode())

    def execute(self) -> dict:
        st = self._load("state") or {}
        if st.get("phase") == "completed":
            res = self._load("result") or {}
            self._raise_if_failed(res)
            return res
        if st.get("phase") == "intent" and self.o.get("on_uncertain", "fail") != "resubmit":
            raise ConnectorError(f"UNCERTAIN SUBMISSION: a previous attempt was about to submit {self.app}.{self.prog} to EBS when it was interrupted, and it is not known "
                                 "whether EBS accepted it. Check View Requests in EBS for that program. If it was NOT submitted, re-run with on_uncertain=resubmit; if it was, "
                                 "do not resubmit.", "UNCERTAIN_SUBMISSION", False)
        if st.get("phase") in (None, "intent"):
            args = self.o.get("arguments") or []
            if not isinstance(args, list) or any(isinstance(a, (dict, list)) for a in args):
                raise ConnectorError("arguments must be a list of simple values (argument1, argument2, ...)", "INVALID_CONFIG", False)
            v = {"application": self.app, "program": self.prog, "description": str(self.o.get("description") or "")[:240] or None, "arguments": [None if a is None else str(a) for a in args]}
            st = {"phase": "intent", "program": f"{self.app}.{self.prog}", "intent_at": self.clock()}
            self._save("state", st)
            try:
                r = self.c.ok("request.submit", self.c.call("request.submit", v), "submit concurrent request")
                body = self.c.check_output("request.submit", self.c.json_of(r, "submit concurrent request"), "submit concurrent request")
            except ConnectorError as e:
                if is_definitive_rejection(e) or e.code == "EBS_API_ERROR":
                    self._save("state", {})  # refused: nothing was submitted, retrying is safe
                    raise
                raise ConnectorError(f"UNCERTAIN SUBMISSION: submitting {self.app}.{self.prog} failed in a way that does not show whether EBS accepted it ({e.code}). "
                                     "Check View Requests before retrying.", "UNCERTAIN_SUBMISSION", False) from e
            rid = dig(body, self.c.catalog.action("request.submit")["response"]["request_id_path"])
            if rid in (None, "", 0, "0"):
                raise ConnectorError(f"the submit answer did not contain a request id; the request may exist ({self.app}.{self.prog}). Check View Requests.", "UNCERTAIN_SUBMISSION", False)
            st = {**st, "phase": "submitted", "request_id": str(rid), "submitted_at": self.clock()}
            self._save("state", st)
        return self._complete(st)

    def _complete(self, st: dict) -> dict:
        a = self.c.catalog.action("request.status")
        r_ = a["response"]
        interval, max_interval = float(self.o.get("poll_interval_seconds", 10)), float(self.o.get("max_poll_interval_seconds", 60))
        deadline = self.clock() + float(self.o.get("timeout_seconds", 3600))
        polls, fails, phase, status, msg, cls = 0, 0, None, None, None, "running"
        finals = [str(x).upper() for x in a.get("final_phases", ["C"])]
        while True:
            try:
                r = self.c.ok("request.status", self.c.call("request.status", {"request_id": st["request_id"]}, retry_non_idempotent=True), "poll request status")
                body = self.c.json_of(r, "poll request status")
                phase, status = dig(body, r_["phase_path"]), dig(body, r_["status_path"])
                msg = dig(body, r_["message_path"]) if r_.get("message_path") else None
                fails = 0
            except ConnectorError as e:
                if not e.retryable or (fails := fails + 1) > 4:
                    raise
                phase = status = None
            polls += 1
            cls = self._classify(status)
            if (str(phase or "").upper() in finals and cls != "running") or cls == "error":
                break
            if self.clock() >= deadline:
                raise ConnectorError(f"EBS request {st['request_id']} is still phase {phase or 'unknown'} after {self.o.get('timeout_seconds', 3600)}s. It continues in EBS; "
                                     "retrying resumes polling (it will NOT be submitted again).", "JOB_TIMEOUT", True)
            self.sleep(interval)
            interval = min(interval * 1.5, max_interval)
        policy = self.o.get("warning_policy", "fail")
        outcome = "failed" if (cls == "error" or (cls == "warning" and policy == "fail")) else ("warning" if cls == "warning" else "succeeded")
        res = {"outcome": outcome, "request_id": st["request_id"], "program": st.get("program"), "phase": phase, "status": status, "message": redact(str(msg or ""), 300) or None,
               "polls": polls, "submitted_at": st.get("submitted_at"), "completed_at": self.clock(), "warning_policy": policy,
               "catalog": {"version": self.c.catalog.version, "overrides": self.c.catalog.digest}, "reason": None if outcome != "failed" else ("status" if cls == "error" else "warnings")}
        self._save("result", res)
        self._save("state", {**st, "phase": "completed"})
        self._raise_if_failed(res)
        return res

    def _classify(self, status: Any) -> str:
        s = str(status or "").upper()
        sm = self.c.catalog.action("request.status")["statuses"]
        for cls in ("ok", "warning", "error"):
            if s in [str(x).upper() for x in sm.get(cls, [])]:
                return cls
        return "running"

    @staticmethod
    def _raise_if_failed(res: dict) -> None:
        if res.get("outcome") == "failed":
            raise ConnectorError(f"EBS request {res.get('request_id')} ({res.get('program')}) ended with status {res.get('status')}"
                                 f"{' (warnings are treated as failures: warning_policy=fail)' if res.get('reason') == 'warnings' else ''}"
                                 "; the completion text (which can contain business data) is in this run's artifacts and the request log is in EBS (View Requests).", "IMPORT_FAILED", False)

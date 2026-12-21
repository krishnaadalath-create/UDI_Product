"""SOAP connector (SOAP 1.1 / 1.2 over HTTP(S)).

A deliberately thin client on the same safe transport as REST (egress policy, IP pinning, bounded responses, retries):
  * Requests are built with ElementTree, so values are always escaped; element names are validated (no XML injection
    through field names).
  * Responses are parsed with defusedxml: DTDs, entities and external references are refused (no XXE / billion laughs).
  * A WSDL (optional `wsdl_url`) is used only to LIST operations and their SOAPActions - it is not used to generate
    types, and imports/includes inside it are never fetched.
  * Not supported: MTOM/attachments, WS-Addressing, WS-ReliableMessaging, WS-Security signing/encryption.

Connection settings: endpoint_url, wsdl_url?, soap_version (1.1|1.2), namespace?, auth_type (+ creds, as REST),
  wss_username/wss_password + wss_password_type (text|digest) for WS-Security UsernameToken, timeout_seconds,
  verify_tls, ca_bundle, rate_limit_per_second, max_retries, max_response_mb, header.<Name>
Source options: namespace, action, params{}, result_path ("GetEmployeesResponse/Employee"), page_size,
  pagination {type: none|offset|page|token, offset_param, limit_param, page_param, size_param, start_page,
              token_param, next_token_path, max_pages}
Target options: namespace, action, params{}, record_param (wrap each record in this element), idempotency_header
Same at-least-once / PARTIAL_WRITE rules as the REST connector: SOAP has no read-back."""
from __future__ import annotations

import base64
import hashlib
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Iterator
from urllib.parse import urlsplit

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

from udi.connectors.files_common import infer
from udi.connectors.http_common import Auth, Resp, SafeHttp, status_error
from udi.connectors.rest_connector import RestConnector, _b, _n
from udi.notifications.safety import redact
from udi.sdk import (Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema, RecordBatch,
                     WriteResult)

NS = {"1.1": "http://schemas.xmlsoap.org/soap/envelope/", "1.2": "http://www.w3.org/2003/05/soap-envelope"}
WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
PW_TEXT = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordText"
PW_DIGEST = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]*$")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _check_name(n: str) -> str:
    if not _NAME.match(str(n)):
        raise ConnectorError(f"'{n}' is not a valid XML element name", "INVALID_CONFIG")
    return str(n)


def _add(parent: ET.Element, name: str, value: Any, ns: str | None) -> None:
    tag = f"{{{ns}}}{_check_name(name)}" if ns else _check_name(name)
    if isinstance(value, list):
        for v in value:
            _add(parent, name, v, ns)
        return
    el = ET.SubElement(parent, tag)
    if isinstance(value, dict):
        for k, v in value.items():
            _add(el, k, v, ns)
    elif value is not None:
        el.text = str(value)


def _flat_el(el: ET.Element, prefix: str = "") -> dict:
    """Element -> flat dict keyed by local names. Attributes become attr_<name>; nested elements join with '_';
    a repeated sibling name gets a numeric suffix (Phone, Phone_2) instead of silently overwriting the first."""
    out: dict = {f"{prefix}attr_{_local(k)}": v for k, v in el.attrib.items()}
    kids = list(el)
    if not kids:
        out[prefix.rstrip("_") if prefix else _local(el.tag)] = (el.text or "").strip()
        return out
    seen: dict[str, int] = {}
    for c in kids:
        name = _local(c.tag)
        seen[name] = seen.get(name, 0) + 1
        key = name if seen[name] == 1 else f"{name}_{seen[name]}"
        if len(c) == 0 and not c.attrib:
            out[f"{prefix}{key}"] = (c.text or "").strip()
        else:
            out.update(_flat_el(c, f"{prefix}{key}_"))
    return out


class SoapConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        s = self.s = dict(config.settings)
        self.endpoint = str(s.get("endpoint_url", "")).strip()
        self.version = str(s.get("soap_version", "1.1"))
        self.http = SafeHttp(timeout=_n(s.get("timeout_seconds"), 30), verify=(s["ca_bundle"] if s.get("ca_bundle") else _b(s.get("verify_tls"), True)),
                             max_response_bytes=int(_n(s.get("max_response_mb"), 50) * 1_000_000), rate_per_second=_n(s.get("rate_limit_per_second"), 0),
                             max_retries=int(_n(s.get("max_retries"), 3)))
        self.auth = Auth(s, self.http)
        self.static_headers = {k[7:]: str(v) for k, v in s.items() if k.startswith("header.")}

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="soap", can_read=True, can_write=True, schema_discovery=True, pagination=True, idempotency=False,
                            auth_methods=["none", "basic", "bearer", "api_key", "oauth2_client_credentials", "ws_security_usernametoken"],
                            secure_agent_compatible=True)

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        s, probs = config.settings, []
        u = urlsplit(str(s.get("endpoint_url", "")))
        if not u.scheme or not u.hostname:
            probs.append("endpoint_url must be an absolute URL")
        elif u.username or u.password:
            probs.append("credentials must not be embedded in endpoint_url")
        if str(s.get("soap_version", "1.1")) not in NS:
            probs.append("soap_version must be 1.1 or 1.2")
        if (s.get("wss_username") or s.get("wss_password")) and not (s.get("wss_username") and s.get("wss_password")):
            probs.append("wss_username and wss_password are both required for WS-Security")
        if s.get("wss_password_type", "text") not in ("text", "digest"):
            probs.append("wss_password_type must be text or digest")
        try:
            probs += Auth(dict(s), self.http).validate()
        except ConnectorError as e:
            probs.append(str(e))
        return probs

    def close(self) -> None:
        self.http.close()

    # ------------------------------------------------------------------ envelope
    def _envelope(self, op: str, ns: str | None, params: dict) -> bytes:
        env_ns = NS[self.version]
        ET.register_namespace("soap", env_ns)
        env = ET.Element(f"{{{env_ns}}}Envelope")
        if self.s.get("wss_username"):
            hdr = ET.SubElement(env, f"{{{env_ns}}}Header")
            sec = ET.SubElement(hdr, f"{{{WSSE}}}Security")
            tok = ET.SubElement(sec, f"{{{WSSE}}}UsernameToken")
            ET.SubElement(tok, f"{{{WSSE}}}Username").text = self.s["wss_username"]
            pw = ET.SubElement(tok, f"{{{WSSE}}}Password")
            if self.s.get("wss_password_type", "text") == "digest":
                nonce = os.urandom(16)
                created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + self.s["wss_password"].encode()).digest()).decode()  # noqa: S324  # nosec B324 - WS-Security UsernameToken PasswordDigest is SHA-1 by specification; not used for storage or signatures
                pw.set("Type", PW_DIGEST); pw.text = digest
                ET.SubElement(tok, f"{{{WSSE}}}Nonce").text = base64.b64encode(nonce).decode()
                ET.SubElement(tok, f"{{{WSU}}}Created").text = created
            else:
                pw.set("Type", PW_TEXT); pw.text = self.s["wss_password"]
        body = ET.SubElement(env, f"{{{env_ns}}}Body")
        opel = ET.SubElement(body, f"{{{ns}}}{_check_name(op)}" if ns else _check_name(op))
        for k, v in params.items():
            _add(opel, k, v, ns)
        return b'<?xml version="1.0" encoding="utf-8"?>' + ET.tostring(env, encoding="utf-8")

    def _call(self, op: str, options: dict, params: dict, *, replay_safe: bool = False, extra_headers: dict | None = None) -> ET.Element:
        ns = options.get("namespace") or self.s.get("namespace")
        body = self._envelope(op, ns, params)
        ctype = "text/xml; charset=utf-8" if self.version == "1.1" else "application/soap+xml; charset=utf-8"
        action = options.get("action", f"{ns.rstrip('/')}/{op}" if ns else op)
        headers = {"Content-Type": ctype, "Accept": "text/xml, application/soap+xml", **self.static_headers, **(extra_headers or {})}
        if self.version == "1.1":
            headers["SOAPAction"] = f'"{action}"'
        else:
            headers["Content-Type"] += f'; action="{action}"'
        for attempt in range(2):
            h, p = dict(headers), {}
            self.auth.apply(h, p)
            # SOAP 1.1 delivers Faults as HTTP 500, which the transport cannot tell from an outage: never replay a 500
            r = self.http.request("POST", self.endpoint, headers=h, params=p, content=body, retry_non_idempotent=replay_safe,
                                  retry_statuses={429, 502, 503, 504})
            if r.status == 401 and self.auth.kind == "oauth2_client_credentials" and attempt == 0:
                self.auth.invalidate()
                continue
            break
        return self._parse(r, op)

    def _parse(self, r: Resp, op: str) -> ET.Element:
        root: ET.Element | None = None
        if r.content.strip():
            try:
                root = SafeET.fromstring(r.content, forbid_dtd=True)
            except DefusedXmlException as e:
                raise ConnectorError("the service returned XML with a DTD or entities, which is refused", "BAD_RESPONSE") from e
            except ET.ParseError:
                root = None
        fault = None
        if root is not None:
            for el in root.iter():
                if _local(el.tag) == "Fault":
                    fault = el
                    break
        if fault is not None:  # SOAP faults arrive as HTTP 500 (1.1) or 4xx/5xx: report the fault, not the status
            code = next((e.text for e in fault.iter() if _local(e.tag) in ("faultcode", "Value") and e.text), "")
            msg = next((e.text for e in fault.iter() if _local(e.tag) in ("faultstring", "Text") and e.text), "")
            raise ConnectorError(redact(f"SOAP fault in {op}: {code} {msg}".strip(), 300), "SOAP_FAULT", False)
        if not 200 <= r.status < 300:
            raise status_error(r, f"call {op}")
        if root is None:
            raise ConnectorError("the service returned a response that is not XML", "BAD_RESPONSE")
        body = next((e for e in root if _local(e.tag) == "Body"), None)
        if body is None:
            raise ConnectorError("response has no SOAP Body", "BAD_RESPONSE")
        return body

    def test_connection(self) -> None:
        if self.s.get("wsdl_url"):
            self.list_operations()
            return
        h, p = {}, {}
        self.auth.apply(h, p)
        r = self.http.request("GET", self.endpoint, headers=h, params=p)
        if r.status in (401, 403):
            raise status_error(r, "connection test")
        if r.status >= 500 and r.status != 500:  # many SOAP endpoints answer a bare GET with 405/500; 502/503/504 mean unreachable
            raise status_error(r, "connection test")

    def list_operations(self) -> list[dict]:
        url = self.s.get("wsdl_url")
        if not url:
            raise ConnectorError("wsdl_url is not configured", "INVALID_CONFIG")
        h, p = {}, {}
        self.auth.apply(h, p)
        r = self.http.request("GET", url, headers=h, params=p)
        if r.status != 200:
            raise status_error(r, "fetch WSDL")
        try:
            root = SafeET.fromstring(r.content, forbid_dtd=True)
        except (DefusedXmlException, ET.ParseError) as e:
            raise ConnectorError("the WSDL is not valid, safe XML", "BAD_RESPONSE") from e
        tns = root.attrib.get("targetNamespace")
        actions: dict[str, str] = {}
        for binding in (e for e in root.iter() if _local(e.tag) == "binding"):
            for op in (e for e in binding if _local(e.tag) == "operation"):
                for soap_op in (e for e in op if _local(e.tag) == "operation" and "soapAction" in e.attrib):
                    actions[op.attrib.get("name", "")] = soap_op.attrib["soapAction"]
        ops = sorted({o.attrib["name"] for pt in root.iter() if _local(pt.tag) == "portType"
                      for o in pt if _local(o.tag) == "operation" and "name" in o.attrib})
        return [{"name": o, "action": actions.get(o), "namespace": tns} for o in ops]

    def get_metadata(self) -> dict:
        meta = super().get_metadata()
        if self.s.get("wsdl_url"):
            try:
                meta["operations"] = self.list_operations()
            except ConnectorError as e:
                meta["operations_error"] = str(e)
        return meta

    # ------------------------------------------------------------------ read
    def read(self, object_name, *, batch_size, cursor=None, options=None) -> Iterator[RecordBatch]:
        o = options or {}
        pg = o.get("pagination") or {"type": "none"}
        ptype = pg.get("type", "none")
        if ptype not in ("none", "offset", "page", "token"):
            raise ConnectorError(f"unknown pagination type '{ptype}'", "INVALID_CONFIG")
        size = int(o.get("page_size") or pg.get("page_size") or 100)
        max_pages = int(pg.get("max_pages", 10_000))
        import json as _json
        state = _json.loads(cursor) if cursor else {}
        offset, page, tok = int(state.get("offset", 0)), int(state.get("page", pg.get("start_page", 1))), state.get("token")
        for _ in range(max_pages):
            params = dict(o.get("params") or {})
            if ptype == "offset":
                params[pg.get("limit_param", "limit")], params[pg.get("offset_param", "offset")] = size, offset
            elif ptype == "page":
                params[pg.get("page_param", "page")], params[pg.get("size_param", "pageSize")] = page, size
            elif ptype == "token" and tok:
                params[pg.get("token_param", "token")] = tok
            body = self._call(object_name, o, params, replay_safe=True)  # reads are queries: replaying them is safe
            rows = self._records(body, o.get("result_path", ""))
            nxt = None
            if rows:
                if ptype == "offset":
                    offset += len(rows); nxt = {"offset": offset}
                elif ptype == "page":
                    page += 1; nxt = {"page": page}
                elif ptype == "token":
                    t = self._find_text(body, pg.get("next_token_path", ""))
                    tok = t; nxt = {"token": t} if t else None
            for i in range(0, len(rows), max(1, batch_size)):
                last = i + batch_size >= len(rows)
                yield RecordBatch(records=rows[i:i + batch_size], next_cursor=_json.dumps(nxt) if (last and nxt) else None)
            if not rows or nxt is None or ptype == "none":
                return
        raise ConnectorError(f"stopped after max_pages={max_pages}", "TOO_MANY_PAGES")

    @staticmethod
    def _find_text(body: ET.Element, path: str) -> str | None:
        if not path:
            return None
        cur = [body]
        for part in [p for p in path.split("/") if p]:
            cur = [c for el in cur for c in el if _local(c.tag) == part]
            if not cur:
                return None
        return (cur[0].text or "").strip() or None

    @staticmethod
    def _records(body: ET.Element, path: str) -> list[dict]:
        parts = [p for p in path.split("/") if p]
        if not parts:
            kids = list(body)
            if len(kids) == 1 and len(kids[0]):
                # <Response><Item/><Item/></Response>: when the wrapper's children all share one name they ARE the records;
                # a wrapper of mixed elements is itself one record.
                if len({_local(c.tag) for c in kids[0]}) == 1:
                    kids = list(kids[0])
            return [_flat_el(k) for k in kids]
        cur = [body]
        for part in parts:
            cur = [c for el in cur for c in el if _local(c.tag) == part]
        return [_flat_el(el) for el in cur]

    def discover_schema(self, object_name, options=None) -> ObjectSchema:
        o = dict(options or {})
        o["pagination"] = {**(o.get("pagination") or {"type": "none"}), "max_pages": 1}
        rows = [r for b in self.read(object_name, batch_size=100, options=o) for r in b.records][:100]
        if not rows:
            raise ConnectorError("the operation returned no records to infer a schema from", "EMPTY")
        cols: list[str] = []
        for r in rows:
            cols += [c for c in r if c not in cols]
        return ObjectSchema(name=object_name, fields=[FieldSchema(name=c, type=infer([r.get(c) for r in rows])) for c in cols])

    # ------------------------------------------------------------------ write
    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        o = options or {}
        idem = o.get("idempotency_header")
        applied = 0
        for i, rec in enumerate(records):
            params = dict(o.get("params") or {})
            if o.get("record_param"):
                params[o["record_param"]] = rec
            else:
                params.update(rec)
            try:
                self._call(object_name, o, params, replay_safe=bool(idem), extra_headers={idem: f"{idempotency_key}:{i}"} if idem else None)
            except ConnectorError as e:
                raise RestConnector._partial(ConnectorError(f"{e} (record {i + 1} of {len(records)})", e.code, e.retryable), applied, len(records), bool(idem)) from None
            applied += 1
        return WriteResult(written=applied)

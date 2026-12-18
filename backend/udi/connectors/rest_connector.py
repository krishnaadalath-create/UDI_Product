"""REST/JSON connector.

Connection settings (flat strings; secrets are merged in by the registry, never stored with the flow):
  base_url, auth_type (none|basic|bearer|api_key|oauth2_client_credentials) + username/password | token | api_key
  [api_key_in, api_key_name] | token_url/client_id/client_secret/scope, timeout_seconds, verify_tls,
  rate_limit_per_second, max_retries, follow_redirects, max_response_mb, test_path, ca_bundle (path to a private CA file),
  header.<Name> (static headers)

Source options (per source node):
  method (GET|POST), params{}, body{}, headers{}, records_path ("data.items"), page_size,
  pagination {type: none|offset|page|cursor|next_url|link_header, limit_param, offset_param, has_more_path, page_param, size_param,
              start_page, cursor_param, next_cursor_path, next_path, total_path, max_pages}
Target options:
  method (POST|PUT|PATCH), headers{}, mode (per_record|batch), path_template ("/employees/{id}"), body_key, batch_max,
  idempotency_header, duplicate_statuses[], success_statuses[], id_path, error_path

Delivery semantics: REST has no read-back, so writes are at-least-once. With an idempotency header (or
duplicate_statuses) replays are safe and retried. WITHOUT them, a chunk that fails after some records were already
accepted is NOT retried automatically (PARTIAL_WRITE) - retrying would duplicate those records."""
from __future__ import annotations

import json
import re
from typing import Any, Iterator
from urllib.parse import quote, urljoin, urlsplit

from udi.connectors.files_common import infer
from udi.connectors.http_common import Auth, Resp, SafeHttp, dig, status_error
from udi.connectors.json_connector import _flat
from udi.sdk import (Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema, RecordBatch,
                     WriteResult)

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_.]*)\}")


def _b(v: Any, default: bool) -> bool:
    return default if v in (None, "") else str(v).strip().lower() in ("1", "true", "yes", "y")


def _n(v: Any, default: float) -> float:
    try:
        return float(v) if v not in (None, "") else default
    except (TypeError, ValueError) as e:
        raise ConnectorError(f"'{v}' is not a number", "INVALID_CONFIG") from e


class RestConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        s = self.s = dict(config.settings)
        self.base = str(s.get("base_url", "")).rstrip("/")
        self.http = SafeHttp(timeout=_n(s.get("timeout_seconds"), 30), verify=(s["ca_bundle"] if s.get("ca_bundle") else _b(s.get("verify_tls"), True)),
                             max_response_bytes=int(_n(s.get("max_response_mb"), 50) * 1_000_000),
                             follow_redirects=_b(s.get("follow_redirects"), False), rate_per_second=_n(s.get("rate_limit_per_second"), 0),
                             max_retries=int(_n(s.get("max_retries"), 3)))
        self.auth = Auth(s, self.http)
        self.static_headers = {k[7:]: str(v) for k, v in s.items() if k.startswith("header.")}

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="rest", can_read=True, can_write=True, schema_discovery=True, pagination=True, bulk=True,
                            idempotency=False,  # no read-back: replay safety comes from idempotency headers, see module doc
                            auth_methods=["none", "basic", "bearer", "api_key", "oauth2_client_credentials"], secure_agent_compatible=True)

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        s, probs = config.settings, []
        u = urlsplit(str(s.get("base_url", "")))
        if not u.scheme or not u.hostname:
            probs.append("base_url must be an absolute URL such as https://api.example.com/v1")
        elif u.username or u.password:
            probs.append("credentials must not be embedded in base_url; use auth_type and secrets")
        try:
            probs += Auth(dict(s), self.http).validate()
        except ConnectorError as e:
            probs.append(str(e))
        return probs

    def close(self) -> None:
        self.http.close()

    # ------------------------------------------------------------------ request plumbing
    def _url(self, path: str) -> str:
        p = path.strip()
        if "://" in p or p.startswith("//") or ".." in p.split("/"):
            raise ConnectorError("object must be a path relative to base_url", "INVALID_CONFIG")
        return f"{self.base}/{p.lstrip('/')}" if p else self.base

    def _same_origin(self, url: str) -> str:
        full = urljoin(self.base + "/", url)
        a, b = urlsplit(full), urlsplit(self.base)
        if (a.scheme, a.netloc) != (b.scheme, b.netloc):
            raise ConnectorError("the API returned a link to a different host; refusing to follow it", "EGRESS_DENIED")
        return full

    def _send(self, method: str, url: str, *, params: dict | None = None, json_body: Any = None, headers: dict | None = None,
              retry_non_idempotent: bool = False, what: str = "request") -> Resp:
        for attempt in range(2):  # a 401 with OAuth gets exactly one token refresh
            h = {"Accept": "application/json", **self.static_headers, **(headers or {})}
            p = dict(params or {})
            self.auth.apply(h, p)
            r = self.http.request(method, url, headers=h, params=p, json=json_body, retry_non_idempotent=retry_non_idempotent)
            if r.status == 401 and self.auth.kind == "oauth2_client_credentials" and attempt == 0:
                self.auth.invalidate()
                continue
            return r
        return r  # pragma: no cover

    def test_connection(self) -> None:
        path = str(self.s.get("test_path", ""))
        r = self._send("GET", self._url(path), what="connection test")
        if not 200 <= r.status < 400:
            raise status_error(r, "connection test")

    # ------------------------------------------------------------------ read
    def read(self, object_name, *, batch_size, cursor=None, options=None) -> Iterator[RecordBatch]:
        o = options or {}
        method = str(o.get("method", "GET")).upper()
        if method not in ("GET", "POST"):
            raise ConnectorError("read method must be GET or POST", "INVALID_CONFIG")
        pg = o.get("pagination") or {"type": "none"}
        ptype = pg.get("type", "none")
        if ptype not in ("none", "offset", "page", "cursor", "next_url", "link_header"):
            raise ConnectorError(f"unknown pagination type '{ptype}'", "INVALID_CONFIG")
        size = int(o.get("page_size") or pg.get("page_size") or 100)
        max_pages = int(pg.get("max_pages", 10_000))
        base_params = dict(o.get("params") or {})
        state = json.loads(cursor) if cursor else {}
        first_url = self._url(object_name)
        next_url: str | None = self._same_origin(state["url"]) if state.get("url") else None
        offset, page, tok = int(state.get("offset", 0)), int(state.get("page", pg.get("start_page", 1))), state.get("cursor")
        for _ in range(max_pages):
            params = dict(base_params)
            if next_url is None:  # url-following styles carry their own query string after the first request
                if ptype == "offset":
                    params[pg.get("limit_param", "limit")], params[pg.get("offset_param", "offset")] = size, offset
                elif ptype == "page":
                    params[pg.get("page_param", "page")], params[pg.get("size_param", "per_page")] = page, size
                elif ptype == "cursor":
                    if tok:
                        params[pg.get("cursor_param", "cursor")] = tok
                    if pg.get("size_param"):
                        params[pg["size_param"]] = size
            r = self._send(method, next_url or first_url, params=None if next_url else params, json_body=o.get("body"),
                           headers=o.get("headers"), what=f"read {object_name}")
            if not 200 <= r.status < 300:
                raise status_error(r, f"read {object_name}")
            body = r.json()
            rows = self._rows(body, o.get("records_path", ""))
            nxt: dict | None = None
            if rows:
                if ptype == "offset":
                    offset += len(rows)
                    total = dig(body, pg["total_path"]) if pg.get("total_path") else None
                    more = dig(body, pg["has_more_path"]) if pg.get("has_more_path") else None  # e.g. Oracle: "hasMore"
                    nxt = None if ((total is not None and offset >= int(total)) or more is False) else {"offset": offset}
                elif ptype == "page":
                    page += 1
                    tp = dig(body, pg["total_pages_path"]) if pg.get("total_pages_path") else None
                    nxt = None if (tp is not None and page > int(tp)) else {"page": page}
                elif ptype == "cursor":
                    tok = dig(body, pg.get("next_cursor_path", "next_cursor"))
                    nxt = {"cursor": tok} if tok else None
                elif ptype == "next_url":
                    link = dig(body, pg.get("next_path", "next"))
                    nxt = {"url": self._same_origin(str(link))} if link else None
                elif ptype == "link_header":
                    m = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', r.headers.get("link", ""))
                    nxt = {"url": self._same_origin(m.group(1))} if m else None
            for i in range(0, len(rows), max(1, batch_size)):
                last = i + batch_size >= len(rows)
                yield RecordBatch(records=rows[i:i + batch_size], next_cursor=json.dumps(nxt) if (last and nxt) else None)
            if not rows or nxt is None or ptype == "none":
                return
            next_url = nxt.get("url")
        raise ConnectorError(f"stopped after max_pages={max_pages}; raise it if the source really is that large", "TOO_MANY_PAGES")

    @staticmethod
    def _rows(body: Any, path: str) -> list[dict]:
        data = dig(body, path)
        if data is None:
            return []
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise ConnectorError("records_path does not point to a list of objects", "BAD_RESPONSE")
        return [_flat(d if isinstance(d, dict) else {"value": d}) for d in data]

    def discover_schema(self, object_name, options=None) -> ObjectSchema:
        o = dict(options or {})
        o["page_size"] = min(int(o.get("page_size") or 100), 100)
        rows: list[dict] = []
        for b in self.read(object_name, batch_size=100, options={**o, "pagination": {**(o.get("pagination") or {"type": "none"}), "max_pages": 1}}):
            rows += b.records
            break
        if not rows:
            raise ConnectorError("the endpoint returned no records to infer a schema from", "EMPTY")
        cols: list[str] = []
        for r in rows:
            cols += [c for c in r if c not in cols]
        return ObjectSchema(name=object_name, fields=[FieldSchema(name=c, type=infer([r.get(c) for r in rows])) for c in cols])

    # ------------------------------------------------------------------ write
    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        o = options or {}
        method = str(o.get("method", "POST")).upper()
        if method not in ("POST", "PUT", "PATCH"):
            raise ConnectorError("write method must be POST, PUT or PATCH", "INVALID_CONFIG")
        mode = o.get("mode", "per_record")
        if mode not in ("per_record", "batch"):
            raise ConnectorError("mode must be per_record or batch", "INVALID_CONFIG")
        idem_hdr = o.get("idempotency_header")
        dup = {int(x) for x in o.get("duplicate_statuses", [])}
        ok_statuses = {int(x) for x in o.get("success_statuses", [])}
        safe_replay = bool(idem_hdr or dup)
        applied, ids = 0, []
        units = [records[i:i + int(o.get("batch_max", 100))] for i in range(0, len(records), int(o.get("batch_max", 100)))] if mode == "batch" \
            else [[r] for r in records]
        sent = 0
        for ui, unit in enumerate(units):
            path = self._render_path(o.get("path_template") or object_name, unit[0]) if mode == "per_record" else object_name
            body: Any = unit[0] if mode == "per_record" else ({o["body_key"]: unit} if o.get("body_key") else unit)
            headers = {"Content-Type": "application/json", **{str(k): str(v) for k, v in (o.get("headers") or {}).items()}}
            if idem_hdr:
                headers[idem_hdr] = f"{idempotency_key}:{ui}"
            try:
                r = self._send(method, self._url(path), json_body=body, headers=headers, retry_non_idempotent=bool(idem_hdr),
                               what=f"write {object_name}")
            except ConnectorError as e:
                raise self._partial(e, applied, len(records), safe_replay) from e
            good = (r.status in ok_statuses) if ok_statuses else 200 <= r.status < 300
            if good or r.status in dup:
                applied += len(unit)
                sent += 1
                if o.get("id_path") and good:
                    try:
                        v = dig(r.json(), o["id_path"]) if r.content else None
                        ids += [str(v)] if v is not None else []
                    except ConnectorError:
                        pass
                continue
            err = status_error(r, f"write {object_name}")
            detail = ""
            if o.get("error_path"):  # opt-in: pull a server-provided message (may contain data, hence not default)
                try:
                    detail = f" - {str(dig(r.json(), o['error_path']))[:200]}"
                except ConnectorError:
                    pass
            where = f" (record {ui + 1} of {len(units)})" if mode == "per_record" else f" (batch {ui + 1} of {len(units)})"
            e2 = ConnectorError(f"{err}{where}{detail}", err.code, err.retryable)
            raise self._partial(e2, applied, len(records), safe_replay) from None
        return WriteResult(written=applied, external_ids=ids)

    @staticmethod
    def _partial(e: ConnectorError, applied: int, total: int, safe_replay: bool) -> ConnectorError:
        if applied and not safe_replay and e.code != "PARTIAL_WRITE":
            return ConnectorError(f"{e} - {applied} of {total} records in this chunk were already accepted by the remote system; not retrying "
                                  "automatically because that would create duplicates. Configure an idempotency header to make replays safe.",
                                  "PARTIAL_WRITE", False)
        return e

    @staticmethod
    def _render_path(tmpl: str, rec: dict) -> str:
        def sub(m: re.Match) -> str:
            k = m.group(1)
            if k not in rec or rec[k] in (None, ""):
                raise ConnectorError(f"path_template needs field '{k}' but the record has none", "INVALID_RECORD")
            return quote(str(rec[k]), safe="")  # an id such as "../admin" cannot change the path
        return _PLACEHOLDER.sub(sub, tmpl)

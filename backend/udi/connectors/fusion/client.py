"""Fusion HTTP client: catalogue-driven calls over the safe transport (egress policy, IP pinning, bounded, retried)."""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from udi.connectors.fusion.catalog import Catalog, CatalogError, LATEST, render
from udi.connectors.http_common import Auth, Resp, SafeHttp
from udi.connectors.rest_connector import _b, _n
from udi.notifications.safety import redact
from udi.sdk import ConnectorError

DEFAULT_API_VERSION = "11.13.18.05"
# Statuses that prove the server REJECTED a request, so nothing was applied remotely (safe to retry later).
DEFINITIVE_CODES = {"AUTH_FAILED", "NOT_FOUND", "EGRESS_DENIED", "INVALID_CONFIG", "CATALOG_ERROR"}


def is_definitive_rejection(e: ConnectorError) -> bool:
    return e.code in DEFINITIVE_CODES or (e.code.startswith("HTTP_4") and e.code != "HTTP_408")


class FusionClient:
    def __init__(self, settings: dict):
        s = self.s = dict(settings)
        self.base = str(s.get("base_url", "")).rstrip("/")
        self.api_version = str(s.get("api_version") or DEFAULT_API_VERSION)
        self.http = SafeHttp(timeout=_n(s.get("timeout_seconds"), 60), verify=(s["ca_bundle"] if s.get("ca_bundle") else _b(s.get("verify_tls"), True)),
                             max_response_bytes=int(_n(s.get("max_response_mb"), 100) * 1_000_000), rate_per_second=_n(s.get("rate_limit_per_second"), 0),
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

    def close(self) -> None:
        self.http.close()

    def vars(self, **extra: Any) -> dict:
        return {"api_version": self.api_version, **extra}

    def call(self, code: str, variables: dict, *, retry_non_idempotent: bool = False) -> Resp:
        """Execute a catalogue action of kind 'rest'. Returns the response (any status); use `ok()`/`json_of()` to check."""
        try:
            a = self.catalog.action(code)
            if a["kind"] != "rest":
                raise CatalogError(f"{code} is not a REST action")
            v = self.vars(**variables)
            path = render(a["path"], v, encode=True)
            params = render(a.get("params") or {}, v, encode=False)
            body = render(a["body"], v) if a.get("body") is not None else None
        except CatalogError as e:
            raise ConnectorError(f"action {code}: {e}", "CATALOG_ERROR") from e
        url = self.base + path
        for attempt in range(2):
            h, p = {"Accept": "application/json"}, dict(params)
            self.auth.apply(h, p)
            r = self.http.request(a["method"], url, headers=h, params=p, json=body, retry_non_idempotent=retry_non_idempotent)
            if r.status == 401 and self.auth.kind == "oauth2_client_credentials" and attempt == 0:
                self.auth.invalidate()
                continue
            break
        return r

    def ok(self, code: str, r: Resp, what: str) -> Resp:
        a = self.catalog.action(code)
        good = a.get("ok_statuses")
        if (r.status in good) if good else (200 <= r.status < 300):
            return r
        raise self.error(r, what)

    def error(self, r: Resp, what: str) -> ConnectorError:
        title = ""
        try:
            j = json.loads(r.content.decode("utf-8", errors="replace"))
            title = str(j.get("title") or j.get("detail") or "")[:120] if isinstance(j, dict) else ""
            if self.error_detail and isinstance(j, dict):
                det = (j.get("o:errorDetails") or [{}])[0].get("detail") or j.get("detail") or ""
                title = f"{title}: {det}"
        except ValueError:
            pass
        extra = f" ({redact(title)})" if title else ""
        s = r.status
        if s in (401, 403):
            return ConnectorError(f"{what}: authentication/authorization failed (HTTP {s})", "AUTH_FAILED")
        if s == 404:
            return ConnectorError(f"{what}: not found (HTTP 404){extra}", "NOT_FOUND")
        if s in (408, 429) or s >= 500:
            return ConnectorError(f"{what}: HTTP {s}{extra}", f"HTTP_{s}", True)
        return ConnectorError(f"{what}: HTTP {s}{extra}", f"HTTP_{s}")

    def json_of(self, r: Resp, what: str) -> Any:
        try:
            return r.json()
        except ConnectorError as e:
            raise ConnectorError(f"{what}: {e}", "BAD_RESPONSE") from e

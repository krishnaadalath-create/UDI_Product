"""Safe HTTP for connectors (REST, SOAP, future Fusion). Every request:
  * passes the egress policy (SSRF), resolved ONCE and connected to by IP (no DNS-rebinding window) while TLS
    verifies the certificate against the real hostname (SNI extension) - `trust_env=False` so proxy variables can
    not bypass this;
  * is bounded: response size cap, timeout, rate limit, bounded retries honouring Retry-After;
  * never echoes credentials: error text is redacted, headers are never put in messages.
Redirects are off by default; when enabled each hop is re-validated, https->http downgrades are refused and
credentials are dropped when the origin changes."""
from __future__ import annotations

import base64
import random
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Callable
from urllib.parse import urlencode, urljoin

import httpx

from udi.notifications.safety import redact
from udi.sdk import ConnectorError
from udi.sdk.egress import EgressDenied, get_policy

IDEMPOTENT = {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"}
RETRY_STATUSES = {429, 500, 502, 503, 504}  # replayed only when the request is safe to replay (see request())
MAX_REDIRECTS = 3


@dataclass
class Resp:
    status: int
    headers: dict[str, str]
    content: bytes
    url: str

    def json(self) -> Any:
        import json
        try:
            return json.loads(self.content.decode("utf-8-sig"))
        except ValueError as e:
            raise ConnectorError("response is not valid JSON", "BAD_RESPONSE") from e

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


def _retry_after(h: dict[str, str], cap: float) -> float | None:
    v = h.get("retry-after")
    if not v:
        return None
    try:
        return min(float(v), cap)
    except ValueError:
        try:
            return min(max((parsedate_to_datetime(v).timestamp() - time.time()), 0.0), cap)
        except (TypeError, ValueError):
            return None


class SafeHttp:
    def __init__(self, *, timeout: float = 30.0, verify: bool | str = True, max_response_bytes: int = 50_000_000,
                 follow_redirects: bool = False, rate_per_second: float = 0.0, max_retries: int = 3,
                 max_retry_after: float = 30.0, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.timeout, self.verify, self.max_bytes = timeout, verify, max_response_bytes
        self.follow, self.rate, self.max_retries, self.max_retry_after = follow_redirects, rate_per_second, max_retries, max_retry_after
        self._sleep, self._clock, self._last = sleep, clock, float("-inf")
        self.client = httpx.Client(timeout=timeout, verify=verify, follow_redirects=False, trust_env=False,
                                   limits=httpx.Limits(max_connections=5, max_keepalive_connections=2))

    def close(self) -> None:
        self.client.close()

    def _throttle(self) -> None:
        if self.rate > 0:
            wait = self._last + 1.0 / self.rate - self._clock()
            if wait > 0:
                self._sleep(wait)
            self._last = self._clock()

    def request(self, method: str, url: str, *, headers: dict | None = None, params: dict | None = None, json: Any = None,
                content: bytes | None = None, retry_non_idempotent: bool = False, drop_on_redirect: tuple[str, ...] = ("authorization",),
                retry_statuses: set[int] | None = None) -> Resp:
        """Returns the final response (any status). Raises ConnectorError for egress denial / network / size problems.
        retry_non_idempotent: caller guarantees replays are safe (idempotency key) so POST may be retried on 5xx too."""
        method = method.upper()
        headers = dict(headers or {})
        attempt, hops = 0, 0
        while True:
            self._throttle()
            try:
                resp = self._once(method, url, headers, params, json, content)
            except EgressDenied as e:
                raise ConnectorError(f"destination not allowed: {e}", "EGRESS_DENIED") from e
            except httpx.TimeoutException as e:
                resp, err = None, ConnectorError("request timed out", "TIMEOUT", True)
            except httpx.TransportError as e:
                resp, err = None, ConnectorError(redact(f"network error: {type(e).__name__}"), "NETWORK", True)
            else:
                err = None
            if resp is None:  # transport-level failure: only safe to replay when the request is idempotent
                if attempt < self.max_retries and (method in IDEMPOTENT or retry_non_idempotent):
                    self._backoff(attempt, None)
                    attempt += 1
                    continue
                raise err  # type: ignore[misc]
            if 300 <= resp.status < 400 and resp.headers.get("location"):
                if not self.follow or hops >= MAX_REDIRECTS:
                    return resp  # caller sees the 3xx
                nxt = urljoin(url, resp.headers["location"])
                if httpx.URL(url).scheme == "https" and httpx.URL(nxt).scheme != "https":
                    raise ConnectorError("refusing to follow an https -> http redirect", "EGRESS_DENIED")
                if httpx.URL(nxt).netloc != httpx.URL(url).netloc:  # new origin: never forward credentials
                    headers = {k: v for k, v in headers.items() if k.lower() not in drop_on_redirect}
                    params = None
                url, hops = nxt, hops + 1
                if resp.status in (301, 302, 303) and method not in ("GET", "HEAD"):
                    method, json, content = "GET", None, None
                continue
            replay_ok = method in IDEMPOTENT or retry_non_idempotent or resp.status == 429  # 429: rejected before processing
            if resp.status in (RETRY_STATUSES if retry_statuses is None else retry_statuses) and replay_ok and attempt < self.max_retries:
                self._backoff(attempt, _retry_after(resp.headers, self.max_retry_after))
                attempt += 1
                continue
            return resp

    def _backoff(self, attempt: int, retry_after: float | None) -> None:
        self._sleep(retry_after if retry_after is not None else min(0.5 * (2 ** attempt) + random.uniform(0, 0.25), 10.0))

    def _once(self, method, url, headers, params, json, content) -> Resp:
        policy = get_policy()
        u = httpx.URL(url)
        if params:
            u = u.copy_merge_params(params)
        policy.check_scheme(u.scheme)
        port = u.port or (443 if u.scheme == "https" else 80)
        ips = policy.resolve(u.host, port)  # every address here passed the policy; we only ever connect to these
        host_hdr = u.host if (u.port is None or u.port == (443 if u.scheme == "https" else 80)) else f"{u.host}:{u.port}"
        h = {**headers, "Host": host_hdr}
        ext = {"sni_hostname": u.host} if u.scheme == "https" else {}
        r, last_err = None, None
        for ip in ips:  # like a normal client, fall back to the next address - but never to an unvalidated one
            req = self.client.build_request(method, u.copy_with(host=ip), headers=h, json=json, content=content, extensions=ext)
            try:
                r = self.client.send(req, stream=True)
                break
            except httpx.ConnectError as e:
                last_err = e
        if r is None:
            raise last_err  # type: ignore[misc]
        try:
            body = bytearray()
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > self.max_bytes:
                    raise ConnectorError(f"response larger than {self.max_bytes:,} bytes", "TOO_LARGE")
        finally:
            r.close()
        return Resp(r.status_code, {k.lower(): v for k, v in r.headers.items()}, bytes(body), str(u))


# ------------------------------------------------------------------------------------------ auth
class Auth:
    """Builds credentials for requests. Secrets arrive in `settings` (merged from the secrets store by the registry)."""

    def __init__(self, settings: dict, http: SafeHttp, clock: Callable[[], float] = time.time):
        self.kind = (settings.get("auth_type") or "none").lower()
        self.s, self.http, self.clock = settings, http, clock
        self._token: tuple[str, float] | None = None
        if self.kind not in ("none", "basic", "bearer", "api_key", "oauth2_client_credentials"):
            raise ConnectorError(f"unsupported auth_type '{self.kind}'", "INVALID_CONFIG")

    def validate(self) -> list[str]:
        s, k = self.s, self.kind
        need = {"basic": ["username", "password"], "bearer": ["token"], "api_key": ["api_key"],
                "oauth2_client_credentials": ["token_url", "client_id", "client_secret"]}.get(k, [])
        probs = [f"{x} is required for auth_type {k}" for x in need if not s.get(x)]
        if k == "api_key" and s.get("api_key_in", "header") not in ("header", "query"):
            probs.append("api_key_in must be header or query")
        return probs

    def apply(self, headers: dict, params: dict) -> None:
        k, s = self.kind, self.s
        if k == "basic":
            headers["Authorization"] = "Basic " + base64.b64encode(f"{s['username']}:{s['password']}".encode()).decode()
        elif k == "bearer":
            headers["Authorization"] = f"Bearer {s['token']}"
        elif k == "api_key":
            if s.get("api_key_in", "header") == "query":
                params[s.get("api_key_name", "api_key")] = s["api_key"]
            else:
                headers[s.get("api_key_name", "X-API-Key")] = s["api_key"]
        elif k == "oauth2_client_credentials":
            headers["Authorization"] = f"Bearer {self._oauth_token()}"

    def invalidate(self) -> None:
        self._token = None  # next apply() fetches a fresh token (used after a 401)

    def _oauth_token(self) -> str:
        if self._token and self._token[1] - 30 > self.clock():
            return self._token[0]
        s = self.s
        body = {"grant_type": "client_credentials", "client_id": s["client_id"], "client_secret": s["client_secret"]}
        if s.get("scope"):
            body["scope"] = s["scope"]
        r = self.http.request("POST", s["token_url"], content=urlencode(body).encode(),
                              headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
        if r.status != 200:
            raise ConnectorError(f"token endpoint returned HTTP {r.status}", "AUTH_FAILED")
        j = r.json()
        tok = j.get("access_token")
        if not tok:
            raise ConnectorError("token endpoint response has no access_token", "AUTH_FAILED")
        self._token = (tok, self.clock() + float(j.get("expires_in", 300)))
        return tok


def status_error(r: Resp, what: str) -> ConnectorError:
    """Map an unsuccessful HTTP status to a ConnectorError. Body text is NOT included (may echo secrets/data)."""
    s = r.status
    if s in (401, 403):
        return ConnectorError(f"{what}: authentication/authorization failed (HTTP {s})", "AUTH_FAILED")
    if s == 404:
        return ConnectorError(f"{what}: not found (HTTP 404)", "NOT_FOUND")
    if s == 408 or s == 429 or s >= 500:
        return ConnectorError(f"{what}: HTTP {s}", f"HTTP_{s}", True)
    return ConnectorError(f"{what}: HTTP {s}", f"HTTP_{s}")


_PATH = re.compile(r"^[A-Za-z0-9_.\-/\[\]]*$")


def dig(obj: Any, path: str) -> Any:
    """Dotted path into JSON ('data.items', 'a.b[0].c'). Empty path = the object itself."""
    if not path:
        return obj
    if not _PATH.match(path):
        raise ConnectorError(f"invalid path '{path}'", "INVALID_CONFIG")
    cur = obj
    for part in path.replace("[", ".[").split("."):
        if part == "":
            continue
        if part.startswith("["):
            idx = int(part.strip("[]"))
            cur = cur[idx] if isinstance(cur, list) and -len(cur) <= idx < len(cur) else None
        else:
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur is None:
            return None
    return cur

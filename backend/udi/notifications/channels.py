"""Delivery to email (SMTP), Microsoft Teams and generic webhooks. Returns a DeliveryResult; never raises for
delivery problems. `permanent=True` means retrying cannot help (bad address, 4xx, auth failure)."""
from __future__ import annotations

import hashlib
import hmac
import json
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage

import httpx

from udi.notifications import render
from udi.notifications.safety import UnsafeDestination, check_host, check_url, redact


@dataclass
class DeliveryResult:
    ok: bool
    permanent: bool = False
    error: str = ""


def send(kind: str, settings: dict, secrets: dict, payload: dict, delivery_id: str, *, allow_private: bool = False,
         allow_http: bool = False, timeout: float = 15.0) -> DeliveryResult:
    try:
        if kind == "email":
            return _email(settings, secrets, payload, allow_private, timeout)
        if kind == "teams":
            return _post(secrets.get("url", ""), render.to_teams_card(payload), {}, allow_private, allow_http, timeout)
        if kind == "webhook":
            return _webhook(settings, secrets, payload, delivery_id, allow_private, allow_http, timeout)
        return DeliveryResult(False, True, f"unknown channel kind '{kind}'")
    except UnsafeDestination as e:  # re-checked at send time: DNS may have changed since the channel was saved
        return DeliveryResult(False, True, f"blocked: {e}")
    except Exception as e:  # noqa: BLE001 - delivery must never raise into the dispatcher loop
        return DeliveryResult(False, False, redact(f"{type(e).__name__}: {e}"))


def _post(url: str, body: dict, extra_headers: dict, allow_private: bool, allow_http: bool, timeout: float,
          raw: bytes | None = None) -> DeliveryResult:
    if not url:
        return DeliveryResult(False, True, "no destination URL configured")
    check_url(url, allow_private, allow_http)
    content = raw if raw is not None else json.dumps(body).encode()
    try:
        r = httpx.post(url, content=content, headers={"Content-Type": "application/json", "User-Agent": "UDI-Notifier/1.0", **extra_headers},
                       timeout=timeout, follow_redirects=False)  # never follow redirects: a redirect could point inward
    except httpx.TransportError as e:
        return DeliveryResult(False, False, redact(f"network error: {type(e).__name__}"))
    c = r.status_code
    if 200 <= c < 300:
        return DeliveryResult(True)
    msg = f"HTTP {c}"
    if c in (408, 425, 429) or c >= 500:
        return DeliveryResult(False, False, msg)
    return DeliveryResult(False, True, msg + (" (redirect not followed)" if 300 <= c < 400 else ""))


def _webhook(settings: dict, secrets: dict, payload: dict, delivery_id: str, allow_private: bool, allow_http: bool,
             timeout: float) -> DeliveryResult:
    body = {"id": delivery_id, **payload}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    headers = {"X-UDI-Event": payload["event"], "X-UDI-Delivery": delivery_id, "X-UDI-Timestamp": ts}
    key = secrets.get("signing_secret")
    if key:  # receivers verify HMAC-SHA256 over "<timestamp>.<body>" to authenticate us and reject replays
        headers["X-UDI-Signature"] = "sha256=" + hmac.new(key.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return _post(secrets.get("url", ""), body, headers, allow_private, allow_http, timeout, raw=raw)


def _email(settings: dict, secrets: dict, payload: dict, allow_private: bool, timeout: float) -> DeliveryResult:
    host, port = settings.get("host", ""), int(settings.get("port", 587))
    security = settings.get("security", "starttls")
    check_host(host, port, allow_private)
    msg = EmailMessage()
    msg["Subject"], msg["From"] = render.subject(payload), settings["from"]
    msg["To"] = ", ".join(settings["to"])
    msg.set_content(render.to_text(payload))
    msg.add_alternative(render.to_html(payload), subtype="html")
    try:
        ctx = ssl.create_default_context()
        smtp = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx) if security == "ssl" else smtplib.SMTP(host, port, timeout=timeout)
        with smtp:
            smtp.ehlo()
            if security == "starttls":
                smtp.starttls(context=ctx)
                smtp.ehlo()
            if settings.get("username") and secrets.get("password"):
                smtp.login(settings["username"], secrets["password"])
            smtp.send_message(msg)
        return DeliveryResult(True)
    except smtplib.SMTPAuthenticationError as e:
        return DeliveryResult(False, True, f"SMTP authentication failed ({e.smtp_code})")
    except smtplib.SMTPRecipientsRefused:
        return DeliveryResult(False, True, "recipient refused by the mail server")
    except smtplib.SMTPResponseException as e:
        return DeliveryResult(False, e.smtp_code >= 500, redact(f"SMTP {e.smtp_code}: {e.smtp_error!r}"))
    except (smtplib.SMTPException, OSError) as e:
        return DeliveryResult(False, False, redact(f"mail server unreachable: {type(e).__name__}"))

"""UDI control-plane API (v1). Authorization is enforced here, in the backend, on every route."""
from __future__ import annotations

import copy
import dataclasses
import os
import shutil
import hmac
import secrets as pysecrets
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from urllib.parse import urlparse
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, func, inspect, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from udi.db import make_engine
from udi.jobs import JobQueue, MemoryQueue, workers as workers_table
from fastapi.responses import Response, StreamingResponse
from udi.agent import AGENT_VERSION
from udi.agent import protocol as AP
from udi.agent.gateway import AgentGateway, set_gateway, version_tuple
from udi.artifacts import ArtifactError, clean_path, get_store
from udi.connectors.fusion import templates as fusion_templates
from udi.connectors.fusion.files import TemplateError
from udi.notifications.catalog import EVENTS, KINDS
from udi.notifications.safety import UnsafeDestination, check_host, check_recipients, check_url
from udi.notifications.service import Dispatcher, notify, notify_execution_finished, notify_execution_started, simple_payload
from udi.scheduling.timing import (in_blackout, next_fire, next_n, tz_of, validate_blackouts, validate_spec)
from udi.platform import agent_exec
from udi.files import catalog as files_catalog
from udi.files import readers as file_readers
from udi.files import service as fsvc
from udi.files import validate as fvalid
from udi.platform import approvals as appr
from udi.platform import passwords as pwpolicy
from udi.platform import sso
from udi.platform import dashboard as dash
from udi.platform import licence as lic
from udi.platform import promotion as promo
from udi.platform import suggestions as sugg
from udi.licensing import core as lcore
from udi.platform import mapping_templates as mt
from udi.platform.executions import StartError, retry_run, start_execution
from udi.platform.registry import CONNECTOR_TYPES, build_registry as _build_registry
from udi.engine.executor import Executor, FlowInvalid
from udi.worker import Worker
from udi.engine.graph import Flow as FlowDef
from udi.engine.graph import validate_flow
from udi.engine.preview import PreviewInvalid, preview_node
from udi.engine.store import Store
from udi.platform import models as m
from udi.platform.security import (read_claims, verify_password as _vp, InMemorySecrets, SecretsProvider, hash_password, looks_secret, make_token,
                                   mask_payload, read_token, verify_password)
from udi.sdk import ConnectionConfig, ConnectorError, ConnectorRegistry



@dataclass
class Settings:
    database_url: str
    jwt_secret: str
    jwt_ttl_seconds: int = 3600
    secrets: SecretsProvider = field(default_factory=InMemorySecrets)
    login_attempts_per_minute: int = 5
    queue: JobQueue = field(default_factory=MemoryQueue)
    # inline_worker: run queued jobs inside the API process right after enqueue. For tests and single-process
    # dev only; production runs `python -m udi.worker` processes.
    inline_worker: bool = False
    worker_stale_seconds: float = 30.0
    previews_per_minute: int = 30
    trigger_calls_per_minute: int = 60
    # Notification destinations: production must keep these False (SSRF protection). Dev/tests may enable them.
    allow_private_destinations: bool = False
    allow_http_destinations: bool = False
    public_url: Optional[str] = None
    # Secure Agent support: the control plane's Ed25519 signing key (base64 raw private key; see `python -m udi.agent keygen-server`).
    agent_signing_key: Optional[str] = None
    agent_min_version: str = "1.0.0"
    agent_key_max_age_days: int = 90
    agent_key_grace_seconds: int = 600
    files: fsvc.FileSettings = field(default_factory=fsvc.FileSettings)  # upload limits, retention and the malware-scan policy (main.py builds it from the environment)
    uploads_per_minute: int = 30
    # Account protection and response hardening (udi.api.main reads these from UDI_LOCKOUT_THRESHOLD / UDI_LOCKOUT_MINUTES / UDI_HSTS / UDI_ALLOWED_ORIGINS / UDI_TRUST_PROXY).
    lockout_threshold: int = 5  # consecutive wrong passwords before a temporary lockout (0 = never lock)
    lockout_minutes: int = 15
    hsts: bool = False  # send Strict-Transport-Security (only when UDI is served over HTTPS)
    allowed_origins: tuple = ()  # extra browser origins allowed to make state-changing calls (the page's own origin and public_url always are)
    trust_proxy: bool = False  # honour X-Forwarded-Host when comparing the Origin header (behind a reverse proxy)
    dashboard_cache_seconds: float = 0.0  # >0: the dashboard's run statistics (the expensive part) are reused for this long per organisation/window/visible environments
    agent_run_stale_seconds: float = 180.0  # an agent-run that stops reporting for this long is failed (Retry resumes it)
    # Licence trust anchors + enforcement. The default here is OFF for direct construction (tests/dev); udi.api.main
    # builds it with LicenceConfig.from_env(), which enforces unless UDI_LICENCE_ENFORCEMENT=off.
    licence: lic.LicenceConfig = field(default_factory=lic.LicenceConfig)

    def __post_init__(self) -> None:
        if len(self.jwt_secret) < 32:
            raise ValueError("jwt_secret must be at least 32 characters")


# ------------------------------------------------------------------ schemas
class LoginIn(BaseModel):
    email: str
    password: str


class UserIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    display_name: str = ""
    password: str = Field(min_length=12)


class SsoProviderIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: str = Field(pattern=r"^(oidc|saml)$")
    issuer: str = Field(default="", max_length=500)
    client_id: str = Field(default="", max_length=300)
    client_secret: Optional[str] = Field(default=None, max_length=2000)  # write-only: stored in the secrets store, never returned
    scopes: str = Field(default="openid email profile", max_length=200)
    idp_entity_id: str = Field(default="", max_length=500)
    idp_sso_url: str = Field(default="", max_length=500)
    idp_certificates: list[str] = Field(default_factory=list, max_length=5)
    sp_entity_id: str = Field(default="", max_length=500)
    allowed_domains: list[str] = Field(default_factory=list, max_length=50)
    jit_provisioning: bool = False
    default_role: str = Field(default="", max_length=64)
    group_claim: str = Field(default="", max_length=100)
    group_role_map: dict[str, str] = Field(default_factory=dict)
    email_claim: str = Field(default="email", max_length=100)
    require_verified_email: bool = True
    enforce: bool = False


class SsoProviderPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    issuer: Optional[str] = Field(default=None, max_length=500)
    client_id: Optional[str] = Field(default=None, max_length=300)
    client_secret: Optional[str] = Field(default=None, max_length=2000)
    scopes: Optional[str] = Field(default=None, max_length=200)
    idp_entity_id: Optional[str] = Field(default=None, max_length=500)
    idp_sso_url: Optional[str] = Field(default=None, max_length=500)
    idp_certificates: Optional[list[str]] = Field(default=None, max_length=5)
    sp_entity_id: Optional[str] = Field(default=None, max_length=500)
    allowed_domains: Optional[list[str]] = Field(default=None, max_length=50)
    jit_provisioning: Optional[bool] = None
    default_role: Optional[str] = Field(default=None, max_length=64)
    group_claim: Optional[str] = Field(default=None, max_length=100)
    group_role_map: Optional[dict[str, str]] = None
    email_claim: Optional[str] = Field(default=None, max_length=100)
    require_verified_email: Optional[bool] = None
    enforce: Optional[bool] = None
    enabled: Optional[bool] = None


class SsoExchangeIn(BaseModel):
    code: str = Field(max_length=200)


class FileOptionsIn(BaseModel):
    description: Optional[str] = Field(default=None, max_length=1000)
    retention_days: Optional[int] = Field(default=None, ge=1, le=36500)
    options: Optional[dict] = None


class AgentExecIn(BaseModel):
    agent_id: str


class LicenceIn(BaseModel):
    artifact: str = Field(min_length=20, max_length=20000)


class SuggestIn(BaseModel):
    source_fields: list[dict] = Field(max_length=2000)
    target_fields: list[dict] = Field(max_length=2000)
    existing: list[dict] = Field(default_factory=list, max_length=2000)  # the step's current mappings: their targets are left alone


class PromotionPathIn(BaseModel):
    stages: list[str] = Field(min_length=2, max_length=12)
    require_successful_run: bool = False


class PromoteIn(BaseModel):
    environment: str
    note: str = Field(default="", max_length=1000)


class MapTemplateIn(BaseModel):
    code: str
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    mappings: list[dict]
    keep_unmapped: bool = False
    notes: str = Field(default="", max_length=1000)


class TemplateVersionIn(BaseModel):
    mappings: list[dict]
    keep_unmapped: bool = False
    notes: str = Field(default="", max_length=1000)


class TemplateTestIn(BaseModel):
    mappings: list[dict]
    keep_unmapped: bool = False
    rows: list[dict] = Field(max_length=50)


class TemplateImportIn(BaseModel):
    document: dict
    code: Optional[str] = None


class PasswordIn(BaseModel):
    password: str = Field(min_length=12, max_length=200)


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str = Field(min_length=12, max_length=200)


class UserPatchIn(BaseModel):
    display_name: str = Field(max_length=200)


class RoleAssignIn(BaseModel):
    role: str
    environment: Optional[str] = None  # None => all environments


class EnvIn(BaseModel):
    code: str = Field(pattern=r"^[A-Z0-9_]{2,32}$")
    name: str


class ConnectionIn(BaseModel):
    code: str = Field(pattern=r"^[A-Za-z0-9_.-]{2,100}$")
    name: str
    connector_type: str


class ConnectionEnvIn(BaseModel):
    settings: dict[str, Any] = Field(default_factory=dict)
    secrets: dict[str, str] = Field(default_factory=dict)
    agent_id: Optional[str] = None  # run this connection through a Secure Agent in the customer network
    secret_refs: dict[str, str] = Field(default_factory=dict)  # setting name -> secret NAME resolved on the agent (never values)


class DiscoverIn(BaseModel):
    environment: str
    object: str
    options: dict[str, Any] = Field(default_factory=dict)


class QueryTestIn(BaseModel):
    environment: str
    object: str = Field(default="query", max_length=300)
    options: dict[str, Any] = Field(default_factory=dict)  # query / params / order_by, or columns for a table or view
    limit: int = Field(default=20, ge=1, le=200)


class FlowIn(BaseModel):
    code: str = Field(pattern=r"^[A-Za-z0-9_.-]{2,100}$")
    name: str
    definition: dict[str, Any]


class DraftIn(BaseModel):
    definition: dict[str, Any]


class DeployIn(BaseModel):
    environment: str


class ApprovalRequestIn(BaseModel):
    flow: str
    version: Optional[int] = None  # publish: omitted = the current draft
    environment: Optional[str] = None  # required for action=deploy; must be omitted for publish
    action: str = Field(default="deploy", pattern="^(deploy|publish)$")
    reason: str = Field(min_length=3, max_length=1000)


class DecisionIn(BaseModel):
    comment: str = Field(default="", max_length=1000)


class PolicyIn(BaseModel):
    required_approvals: int = Field(default=1, ge=1, le=5)
    ttl_hours: int = Field(default=72, ge=1, le=720)


class ExecuteIn(BaseModel):
    flow: str
    version: int
    environment: str


class PreviewIn(BaseModel):
    definition: dict[str, Any]  # the designer's current (possibly unsaved) canvas
    environment: str
    node: str
    flow: Optional[str] = None  # only for the audit trail
    limit: int = Field(50, ge=1, le=200)
    source_rows: int = Field(1000, ge=1, le=10_000)


class RetryPolicy(BaseModel):
    max_retries: int = Field(0, ge=0, le=10)
    delay_seconds: int = Field(300, ge=0, le=86400)


class ScheduleCore(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: str
    spec: dict[str, Any]
    timezone: str = "UTC"
    version: Optional[int] = Field(None, ge=1)  # pinned flow version; None = latest deployed in the environment
    blackouts: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    retry: RetryPolicy = RetryPolicy()
    misfire_grace_seconds: int = Field(300, ge=0, le=86400)


class ScheduleIn(ScheduleCore):
    flow: str
    environment: str
    enabled: bool = True


class SchedulePreviewIn(BaseModel):
    kind: str
    spec: dict[str, Any]
    timezone: str = "UTC"
    blackouts: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    count: int = Field(5, ge=1, le=20)


class TriggerIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    flow: str
    environment: str
    version: Optional[int] = Field(None, ge=1)


class ChannelIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: str
    settings: dict[str, Any] = Field(default_factory=dict)
    secrets: dict[str, str] = Field(default_factory=dict)  # write-only: url / password / signing_secret
    events: list[str] = Field(min_length=1)
    environments: list[str] = Field(default_factory=list)
    flows: list[str] = Field(default_factory=list)
    throttle_seconds: int = Field(300, ge=0, le=86400)
    enabled: bool = True


class TemplateIn(BaseModel):
    definition: dict[str, Any]


class EnrollmentIn(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_. \-]{1,99}$")
    ttl_minutes: int = Field(60, ge=5, le=1440)


class RetryIn(BaseModel):
    targets: Optional[list[str]] = None


def _utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _checksum(defn: dict) -> str:
    return hashlib.sha256(json.dumps(defn, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


log_ready = logging.getLogger("udi.api.ready")


def create_app(settings: Settings) -> FastAPI:
    engine: Engine = make_engine(settings.database_url)
    SessionLocal = sessionmaker(engine, expire_on_commit=False)
    # The execution store gets its OWN connection pool. A request already holds one pooled connection for its platform session; if the store took a second one from the SAME
    # pool, enough concurrent requests would each hold one and wait for another (pool deadlock: every request stalls until the pool timeout, then fails with 500).
    # Found by the load test (docs/PERFORMANCE.md). In-memory SQLite (tests) has one connection by nature, so it shares the engine.
    store_engine: Engine = engine if settings.database_url == "sqlite://" or ":memory:" in settings.database_url else make_engine(settings.database_url)
    app = FastAPI(title="UDI Control Plane", version="1.0.0")
    bearer = HTTPBearer(auto_error=False)
    login_hits: dict[str, deque] = defaultdict(deque)
    app.state.engine = engine
    app.state.store_engine = store_engine
    files_catalog.configure(engine)  # lets the managed_files connector find uploaded files in this process

    @app.middleware("http")
    async def _upload_size_gate(request: Request, call_next):
        """Refuse an oversized upload BEFORE its body is read. A client that does not declare a length is refused too (no unbounded streaming)."""
        if request.method == "POST" and request.url.path == "/api/v1/files":
            cl = request.headers.get("content-length")
            if cl is None:
                return JSONResponse({"error": {"code": "LENGTH_REQUIRED", "message": "uploads must declare their size (Content-Length)"}}, status_code=411)
            try:
                too_big = int(cl) > settings.files.max_bytes + (1 << 20)
            except ValueError:
                too_big = True
            if too_big:
                return JSONResponse({"error": {"code": "TOO_LARGE", "message": f"the upload exceeds the limit of {settings.files.max_bytes / (1 << 20):.0f} MB"}}, status_code=413)
        return await call_next(request)

    def _origin_of(url: str) -> str:
        p = urlparse(url)
        return f"{p.scheme}://{p.netloc}".lower() if p.scheme and p.netloc else ""

    @app.middleware("http")
    async def _browser_protections(request: Request, call_next):
        """(1) CSRF defence in depth: UDI authenticates with a bearer token in a header (never a cookie), so a forged cross-site request cannot carry credentials; this
        additionally refuses state-changing requests whose Origin is not this site, an allowed origin, or the configured public URL. Requests without an Origin
        (agents, scripts, curl) are not browser cross-site requests and pass. (2) Security headers on every response."""
        path = request.url.path
        # The SAML assertion consumer is POSTed by the browser FROM the identity provider's site, so its Origin is legitimately foreign (or "null"). It is protected
        # by the signed response + the single-use state bound to the browser's cookie instead.
        sso_acs = path.startswith("/api/v1/auth/sso/") and path.endswith("/acs")
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not sso_acs:
            origin = request.headers.get("origin")
            if origin is not None:
                host = ((request.headers.get("x-forwarded-host") if settings.trust_proxy else None) or request.headers.get("host", "")).lower()
                ok = origin != "null" and (urlparse(origin).netloc.lower() == host or _origin_of(origin) in {o.rstrip("/").lower() for o in settings.allowed_origins}
                                           or (settings.public_url and _origin_of(origin) == _origin_of(settings.public_url)))
                if not ok:
                    return JSONResponse({"error": {"code": "CSRF_ORIGIN", "message": "cross-site request refused"}}, status_code=403)
        resp = await call_next(request)
        h = resp.headers
        for k, v in (("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"),
                     ("Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=()"), ("Cross-Origin-Opener-Policy", "same-origin"),
                     ("Cross-Origin-Resource-Policy", "same-origin")):
            h.setdefault(k, v)
        if request.url.path.startswith("/api/"):
            h.setdefault("Cache-Control", "no-store")  # API answers (tokens, business data) are never cached
            h.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        if settings.hsts:
            h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp

    @app.exception_handler(HTTPException)
    async def _http_err(_req: Request, exc: HTTPException):
        d = exc.detail if isinstance(exc.detail, dict) else {"code": "ERROR", "message": str(exc.detail)}
        return JSONResponse({"error": d}, status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def _unhandled(_req: Request, exc: Exception):  # never leak internals
        return JSONResponse({"error": {"code": "INTERNAL", "message": "internal error"}}, status_code=500)

    def get_db():
        with SessionLocal() as s:
            yield s

    def current_user(request: Request, cred: HTTPAuthorizationCredentials | None = Depends(bearer),
                     db: Session = Depends(get_db)) -> m.User:
        claims = read_claims(settings.jwt_secret, cred.credentials) if cred else None
        user = db.get(m.User, claims["sub"]) if claims else None
        if not user or not user.is_active:  # deactivation takes effect immediately
            raise err(401, "UNAUTHENTICATED", "invalid or expired credentials")
        if user.password_changed_at and int(claims.get("iat", 0)) < int(user.password_changed_at.replace(tzinfo=timezone.utc).timestamp()):
            raise err(401, "UNAUTHENTICATED", "invalid or expired credentials")  # password changed/reset: older sessions end
        sess = db.get(m.AuthSession, claims.get("jti") or "")  # a token is only honoured while its session is alive
        now = _naive_now()
        if not sess or sess.user_id != user.id or sess.revoked_at is not None or sess.expires_at <= now:
            raise err(401, "UNAUTHENTICATED", "invalid or expired credentials")
        if (now - sess.last_seen_at).total_seconds() > 60:  # at most one write a minute per session
            sess.last_seen_at = now
            db.commit()
        request.state.session_id = sess.id
        return user

    def _new_session(db: Session, user: m.User, request: Request, method: str) -> dict:
        now = _naive_now()
        s = m.AuthSession(user_id=user.id, created_at=now, last_seen_at=now, expires_at=now + timedelta(seconds=settings.jwt_ttl_seconds), method=method,
                          ip=(request.client.host if request.client else "")[:64], user_agent=(request.headers.get("user-agent") or "")[:200])
        db.add(s)
        db.flush()
        return {"access_token": make_token(settings.jwt_secret, user.id, settings.jwt_ttl_seconds, jti=s.id), "token_type": "bearer", "expires_in": settings.jwt_ttl_seconds}

    def _revoke_sessions(db: Session, user_id: str, reason: str, keep: str | None = None) -> int:
        n = 0
        for s in db.scalars(select(m.AuthSession).where(m.AuthSession.user_id == user_id, m.AuthSession.revoked_at.is_(None))):
            if s.id != keep:
                s.revoked_at, s.revoked_reason = _naive_now(), reason
                n += 1
        return n

    def env_by_code(db: Session, user: m.User, code: str) -> m.Environment:
        env = db.scalar(select(m.Environment).where(m.Environment.org_id == user.org_id,
                                                    m.Environment.code == code))
        if not env:
            raise err(404, "NOT_FOUND", f"environment '{code}' not found")
        return env

    def allowed(db: Session, user: m.User, perm: str, env_id: str | None) -> bool:
        rows = db.execute(
            select(m.UserRoleAssignment.environment_id)
            .join(m.RolePermission, m.RolePermission.role_id == m.UserRoleAssignment.role_id)
            .where(m.UserRoleAssignment.user_id == user.id, m.RolePermission.permission_code == perm)).all()
        return any(e is None or (env_id is not None and e == env_id) for (e,) in rows)

    def require_any(db: Session, user: m.User, perm: str) -> None:
        """Org-level objects (flows, connection definitions): the permission in ANY scope suffices. Anything that
        touches an environment (deploy, execute, preview, connection config) uses require(..., env)."""
        n = db.scalar(select(func.count()).select_from(m.UserRoleAssignment)
                      .join(m.RolePermission, m.RolePermission.role_id == m.UserRoleAssignment.role_id)
                      .where(m.UserRoleAssignment.user_id == user.id, m.RolePermission.permission_code == perm))
        if not n:
            raise err(403, "FORBIDDEN", f"missing permission '{perm}'")

    def require(db: Session, user: m.User, perm: str, env: m.Environment | None = None) -> None:
        if not allowed(db, user, perm, env.id if env else None):
            raise err(403, "FORBIDDEN", f"missing permission '{perm}'" + (f" in {env.code}" if env else ""))

    def audit(db: Session, user: m.User | None, action: str, etype: str = "", eid: str = "",
              env: str | None = None, **detail) -> None:
        db.add(m.AuditEvent(org_id=user.org_id if user else None, actor_id=user.id if user else None,
                            action=action, entity_type=etype, entity_id=eid, environment_code=env, detail=detail))

    def build_registry(db: Session, user: m.User, env: m.Environment | None, with_secrets: bool) -> ConnectorRegistry:
        return _build_registry(db, user.org_id, env, settings.secrets, with_secrets)

    def enqueue(run_id: str, targets: list[str] | None = None) -> None:
        settings.queue.enqueue({"run_id": run_id, "targets": targets})
        if settings.inline_worker:
            Worker(settings.queue, engine, settings.secrets, worker_id="inline", lease_s=300).drain()

    def get_flow(db: Session, user: m.User, code: str) -> m.Flow:
        f = db.scalar(select(m.Flow).where(m.Flow.org_id == user.org_id, m.Flow.code == code))
        if not f:
            raise err(404, "NOT_FOUND", f"flow '{code}' not found")
        return f

    def parse_def(defn: dict, code: str) -> FlowDef:
        try:
            return FlowDef.model_validate({**defn, "code": code})
        except Exception as e:  # noqa: BLE001
            raise err(422, "INVALID_DEFINITION", str(e).splitlines()[0]) from e

    def _lic_guard(fn, *a):
        try:
            return fn(*a)
        except lic.LicenceBlock as e:
            raise err(403, e.code, e.message) from e

    def _lic_start(db: Session, org_id: str) -> None:
        try:
            lic.check_capacity(db, org_id, settings.licence, exec_store())
        except lic.LicenceBlock as e:
            raise StartError(e.code, e.message) from e

    _dash_cache: dict = {}
    _dash_lock = threading.Lock()

    def exec_store() -> Store:
        return Store(store_engine, create_tables=False)

    def run_env(db: Session, user: m.User, run: dict | None) -> m.Environment:
        """Resolve a run's environment; 404 for missing OR cross-org runs (no existence leak)."""
        env = None
        if run and run.get("org_id") == user.org_id and run.get("environment_code"):
            env = db.scalar(select(m.Environment).where(m.Environment.org_id == user.org_id,
                                                        m.Environment.code == run["environment_code"]))
        if not env:
            raise err(404, "NOT_FOUND", "execution not found")
        return env

    # ------------------------------------------------------------------ auth
    @app.post("/api/v1/auth/login")
    def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
        k = f"{body.email.lower()}|{request.client.host if request.client else ''}"
        q, now = login_hits[k], time.time()
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= settings.login_attempts_per_minute:
            raise err(429, "RATE_LIMITED", "too many login attempts")
        q.append(now)
        user = db.scalar(select(m.User).where(m.User.email == body.email.lower()))
        locked = bool(user and user.locked_until and user.locked_until > _naive_now())
        pw_ok = bool(user and user.password_hash and verify_password(body.password, user.password_hash))  # always verified: a locked account answers in the same time
        if not user:
            verify_password(body.password, "scrypt$AAAA$AAAA")  # keep timing similar
        ok = bool(pw_ok and user.is_active and not locked)
        if ok and _sso_enforced(db, user) and not allowed(db, user, "user.manage", None):  # only after a CORRECT password, so this never confirms an account exists
            audit(db, user, "auth.password_refused_sso", "user", user.id)
            db.commit()
            raise err(403, "SSO_REQUIRED", "your organisation requires single sign-on")
        if user and user.is_active and not locked and not pw_ok and settings.lockout_threshold > 0:
            user.failed_logins = (user.failed_logins or 0) + 1
            if user.failed_logins >= settings.lockout_threshold:
                user.locked_until, user.failed_logins = _naive_now() + timedelta(minutes=settings.lockout_minutes), 0
                audit(db, user, "auth.account_locked", "user", user.id, minutes=settings.lockout_minutes)
        if ok:
            user.failed_logins, user.locked_until = 0, None
        if ok:
            audit(db, user, "auth.login", "user", user.id, email=body.email.lower())
        else:  # attributed to the account's organisation (so its administrators can see attacks on it), with no actor: nobody authenticated
            db.add(m.AuditEvent(org_id=user.org_id if user else None, actor_id=None, action="auth.login_failed", entity_type="user", entity_id=user.id if user else "",
                                environment_code=None, detail={"email": body.email.lower(), **({"locked": True} if locked else {})}))
        out = _new_session(db, user, request, "password") if ok else None
        db.commit()
        if not ok:  # the same answer for a wrong password, an unknown account, an inactive account and a locked account: nothing to enumerate
            raise err(401, "UNAUTHENTICATED", "invalid credentials")
        return out

    @app.post("/api/v1/auth/logout")
    def logout(request: Request, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        s = db.get(m.AuthSession, request.state.session_id)
        s.revoked_at, s.revoked_reason = _naive_now(), "logout"
        audit(db, user, "auth.logout", "user", user.id)
        db.commit()
        return {"ok": True}

    def _session_view(s: m.AuthSession, current: str | None) -> dict:
        return {"id": s.id, "created_at": s.created_at, "last_seen_at": s.last_seen_at, "expires_at": s.expires_at, "ip": s.ip, "user_agent": s.user_agent,
                "method": s.method, "current": s.id == current}

    def _live_sessions(db: Session, user_id: str) -> list[m.AuthSession]:
        return list(db.scalars(select(m.AuthSession).where(m.AuthSession.user_id == user_id, m.AuthSession.revoked_at.is_(None), m.AuthSession.expires_at > _naive_now())
                               .order_by(m.AuthSession.created_at.desc())))

    @app.get("/api/v1/auth/sessions")
    def my_sessions(request: Request, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        return {"items": [_session_view(s, request.state.session_id) for s in _live_sessions(db, user.id)]}

    @app.delete("/api/v1/auth/sessions/{sid}")
    def end_my_session(sid: str, request: Request, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        s = db.get(m.AuthSession, sid)
        if not s or s.user_id != user.id or s.revoked_at is not None:
            raise err(404, "NOT_FOUND", "session not found")
        s.revoked_at, s.revoked_reason = _naive_now(), "ended by user"
        audit(db, user, "auth.session_ended", "user", user.id, own=sid == request.state.session_id)
        db.commit()
        return {"ok": True}

    @app.post("/api/v1/auth/sessions/revoke-others")
    def end_other_sessions(request: Request, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        n = _revoke_sessions(db, user.id, "ended by user", keep=request.state.session_id)
        audit(db, user, "auth.sessions_ended", "user", user.id, count=n)
        db.commit()
        return {"ended": n}

    @app.get("/api/v1/me")
    def me(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        rows = db.execute(select(m.Role.name, m.Environment.code)
                          .select_from(m.UserRoleAssignment)
                          .join(m.Role, m.Role.id == m.UserRoleAssignment.role_id)
                          .outerjoin(m.Environment, m.Environment.id == m.UserRoleAssignment.environment_id)
                          .where(m.UserRoleAssignment.user_id == user.id)).all()
        perms = db.execute(select(m.RolePermission.permission_code, m.Environment.code)
                           .select_from(m.UserRoleAssignment)
                           .join(m.RolePermission, m.RolePermission.role_id == m.UserRoleAssignment.role_id)
                           .outerjoin(m.Environment, m.Environment.id == m.UserRoleAssignment.environment_id)
                           .where(m.UserRoleAssignment.user_id == user.id)).all()
        return {"id": user.id, "email": user.email, "roles": [{"role": r, "environment": e} for r, e in rows],
                "permissions": [{"permission": p, "environment": e}
                                for p, e in sorted(set(perms), key=lambda x: (x[0], x[1] or ""))]}

    # ------------------------------------------------------------------ single sign-on (decisions #83-88)
    sso_net = sso.Net(allow_private=settings.allow_private_destinations, allow_http=settings.allow_http_destinations)

    def _sso_enforced(db: Session, user: m.User) -> bool:
        return bool(db.scalar(select(func.count()).select_from(m.SsoProvider).where(m.SsoProvider.org_id == user.org_id, m.SsoProvider.enabled.is_(True), m.SsoProvider.enforce.is_(True))))

    def _base(request: Request) -> str:
        return (settings.public_url or str(request.base_url)).rstrip("/")

    def _urls(request: Request, p: m.SsoProvider) -> dict:
        b = _base(request)
        return {"redirect_uri": f"{b}/api/v1/auth/sso/callback", "acs_url": f"{b}/api/v1/auth/sso/{p.id}/acs", "metadata_url": f"{b}/api/v1/auth/sso/{p.id}/metadata",
                "start_url": f"{b}/api/v1/auth/sso/{p.id}/start"}

    def _sso_cookie(resp, request: Request, binding: str | None) -> None:
        secure = _base(request).startswith("https://")
        kw = dict(httponly=True, secure=secure, samesite="none" if secure else "lax", path="/api/v1/auth/sso", max_age=sso.STATE_TTL)  # None+Secure so a SAML POST from the IdP carries it
        if binding is None:
            resp.delete_cookie("udi_sso", path="/api/v1/auth/sso")
        else:
            resp.set_cookie("udi_sso", binding, **kw)

    def _sso_fail(db: Session, request: Request, e: "sso.SsoError", p: m.SsoProvider | None) -> Response:
        db.add(m.AuditEvent(org_id=p.org_id if p else None, actor_id=None, action="auth.sso_failed", entity_type="sso_provider", entity_id=p.id if p else "", environment_code=None,
                            detail={"reason": e.code, "detail": e.detail[:300]}))
        db.commit()
        r = Response(status_code=303, headers={"Location": f"/login?sso_error={e.code}"})
        _sso_cookie(r, request, None)
        return r

    def _sso_success(db: Session, request: Request, p: m.SsoProvider, ident: "sso.Identity", tx: m.SsoTransaction) -> Response:
        user, created = sso.resolve_user(db, p, ident)
        if created:
            try:
                lic.check_email(db, user.org_id, settings.licence, user.email)
            except lic.LicenceBlock as e:
                db.rollback()
                raise sso.SsoError("licence", e.code) from e
        user.failed_logins, user.locked_until = 0, None
        code = sso.new_exchange(db, user.id, p.kind, tx.return_to)
        db.add(m.AuditEvent(org_id=user.org_id, actor_id=user.id, action="auth.sso_login", entity_type="sso_provider", entity_id=p.id, environment_code=None,
                            detail={"provider": p.name, "created": created}))
        db.commit()
        r = Response(status_code=303, headers={"Location": f"/login/sso?code={code}"})
        _sso_cookie(r, request, None)
        return r

    @app.get("/api/v1/auth/sso/providers")
    def sso_public_providers(db: Session = Depends(get_db)):
        """What the sign-in page needs: the NAMES of enabled providers and where to start. No configuration, no organisation data."""
        return {"items": [{"id": p.id, "name": p.name, "kind": p.kind} for p in db.scalars(select(m.SsoProvider).where(m.SsoProvider.enabled.is_(True)).order_by(m.SsoProvider.name))]}

    def _enabled(db: Session, pid: str) -> m.SsoProvider:
        p = db.get(m.SsoProvider, pid)
        if not p or not p.enabled:
            raise err(404, "NOT_FOUND", "single sign-on provider not found")
        return p

    @app.get("/api/v1/auth/sso/{pid}/start")
    def sso_start(pid: str, request: Request, return_to: str = "/", db: Session = Depends(get_db)):
        p = _enabled(db, pid)
        try:
            if p.kind == "oidc":
                url, binding = sso.oidc_start(db, p, sso_net, _urls(request, p)["redirect_uri"], return_to)
            else:
                url, binding = sso.saml_start(db, p, _urls(request, p)["acs_url"], return_to)
            sso.purge(db)
            db.commit()
        except sso.SsoError as e:
            return _sso_fail(db, request, e, p)
        r = Response(status_code=303, headers={"Location": url})
        _sso_cookie(r, request, binding)
        return r

    @app.get("/api/v1/auth/sso/callback")
    def sso_callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None, db: Session = Depends(get_db)):
        p = None
        try:
            tx0 = db.get(m.SsoTransaction, state) if state and len(state) <= 64 else None
            p = db.get(m.SsoProvider, tx0.provider_id) if tx0 else None
            tx = sso.take_transaction(db, state, request.cookies.get("udi_sso"))
            db.commit()  # the state is spent even if everything after this fails
            if not p or not p.enabled or p.kind != "oidc":
                raise sso.SsoError("state_invalid", "provider unavailable")
            if error:
                raise sso.SsoError("idp_denied", error[:100])
            if not code or len(code) > 2000:
                raise sso.SsoError("token_failed", "no authorization code")
            secret = settings.secrets.get(p.client_secret_ref).get("client_secret") if p.client_secret_ref else None
            ident = sso.oidc_identity(p, sso_net, secret, tx, code, _urls(request, p)["redirect_uri"])
            return _sso_success(db, request, p, ident, tx)
        except sso.SsoError as e:
            db.rollback()
            return _sso_fail(db, request, e, p)

    @app.post("/api/v1/auth/sso/{pid}/acs")
    def sso_acs(pid: str, request: Request, SAMLResponse: str = Form(default="", max_length=2_000_000), RelayState: str = Form(default="", max_length=100),
                db: Session = Depends(get_db)):
        p = db.get(m.SsoProvider, pid)
        try:
            if not p or not p.enabled or p.kind != "saml":
                raise sso.SsoError("state_invalid", "provider unavailable")
            tx = sso.take_transaction(db, RelayState, request.cookies.get("udi_sso"))
            db.commit()
            if tx.provider_id != p.id:
                raise sso.SsoError("state_invalid", "state belongs to another provider")
            ident = sso.saml_identity(db, p, SAMLResponse, tx, _urls(request, p)["acs_url"])
            return _sso_success(db, request, p, ident, tx)
        except sso.SsoError as e:
            db.rollback()
            return _sso_fail(db, request, e, p)

    @app.get("/api/v1/auth/sso/{pid}/metadata")
    def sso_metadata(pid: str, request: Request, db: Session = Depends(get_db)):
        p = _enabled(db, pid)
        if p.kind != "saml":
            raise err(404, "NOT_FOUND", "not a SAML provider")
        return Response(sso.sp_metadata(p, _urls(request, p)["acs_url"]), media_type="application/samlmetadata+xml")

    @app.post("/api/v1/auth/sso/exchange")
    def sso_exchange(body: SsoExchangeIn, request: Request, db: Session = Depends(get_db)):
        """The page trades the one-time code (valid 60 s, once) for a session token. The token itself never appears in a URL, history entry or referrer."""
        try:
            ex = sso.take_exchange(db, body.code)
        except sso.SsoError:
            db.commit()
            raise err(401, "UNAUTHENTICATED", "invalid or expired sign-in code") from None
        user = db.get(m.User, ex.user_id)
        if not user or not user.is_active:
            db.commit()
            raise err(401, "UNAUTHENTICATED", "invalid or expired sign-in code")
        out = _new_session(db, user, request, ex.method)
        db.commit()
        return {**out, "return_to": ex.return_to}

    # --- administration (sso.manage)
    def _sso_view(request: Request, p: m.SsoProvider) -> dict:
        return {"id": p.id, "name": p.name, "kind": p.kind, "enabled": p.enabled, "issuer": p.issuer, "client_id": p.client_id, "has_client_secret": bool(p.client_secret_ref),
                "scopes": p.scopes, "idp_entity_id": p.idp_entity_id, "idp_sso_url": p.idp_sso_url, "idp_certificates": len(p.idp_certificates or []),
                "sp_entity_id": p.sp_entity_id, "allowed_domains": p.allowed_domains, "jit_provisioning": p.jit_provisioning, "default_role": p.default_role,
                "group_claim": p.group_claim, "group_role_map": p.group_role_map, "email_claim": p.email_claim, "require_verified_email": p.require_verified_email,
                "enforce": p.enforce, "created_at": p.created_at, **_urls(request, p)}

    def _sso_own(db: Session, user: m.User, pid: str) -> m.SsoProvider:
        p = db.get(m.SsoProvider, pid)
        if not p or p.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "single sign-on provider not found")
        return p

    def _sso_validate(db: Session, p: m.SsoProvider) -> None:
        def bad(msg: str):
            raise err(422, "INVALID_SSO", msg)
        if p.kind == "oidc":
            if not p.issuer or not p.client_id:
                bad("an OpenID Connect provider needs an issuer and a client id")
            try:
                check_url(p.issuer, settings.allow_private_destinations, settings.allow_http_destinations)
            except UnsafeDestination as e:
                bad(f"issuer: {e}")
        else:
            if not p.idp_entity_id or not p.idp_sso_url or not p.idp_certificates:
                bad("a SAML provider needs the identity provider's entity id, sign-on URL and at least one signing certificate")
            sch = urlparse(p.idp_sso_url)  # only the BROWSER goes there (we never call it), so no DNS/SSRF check: an internal identity provider is legitimate. Plain http only in dev.
            if not sch.netloc or sch.scheme != "https" and not (sch.scheme == "http" and settings.allow_http_destinations):
                bad("the sign-on URL must be an https URL")
            from cryptography import x509
            for c in p.idp_certificates:
                try:
                    x509.load_pem_x509_certificate(c.encode())
                except Exception:  # noqa: BLE001
                    bad("a signing certificate is not a valid PEM certificate")
        p.allowed_domains = sorted({d.strip().lower().lstrip("@") for d in (p.allowed_domains or []) if d.strip()})
        if p.jit_provisioning:
            if not p.allowed_domains:
                bad("automatic account creation requires at least one allowed e-mail domain")
            if not p.default_role:
                bad("automatic account creation requires a default role")
        for rn in {p.default_role, *p.group_role_map.values()} - {""}:
            role = db.scalar(select(m.Role).where(m.Role.name == rn))
            if not role:
                bad(f"role '{rn}' does not exist")
            if {"user.manage", "sso.manage"} & {rp.permission_code for rp in role.permissions}:  # an identity provider must never be able to mint administrators
                bad(f"role '{rn}' can administer users or sign-in and cannot be assigned automatically")

    @app.get("/api/v1/sso/providers")
    def sso_list(request: Request, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "sso.manage")
        return {"items": [_sso_view(request, p) for p in db.scalars(select(m.SsoProvider).where(m.SsoProvider.org_id == user.org_id).order_by(m.SsoProvider.name))]}

    @app.post("/api/v1/sso/providers", status_code=201)
    def sso_create(body: SsoProviderIn, request: Request, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "sso.manage")
        p = m.SsoProvider(org_id=user.org_id, created_by=user.id, enabled=False, **body.model_dump(exclude={"client_secret"}))
        _sso_validate(db, p)
        db.add(p)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", "a provider with that name already exists") from None
        if not p.sp_entity_id and p.kind == "saml":
            p.sp_entity_id = _urls(request, p)["metadata_url"]
        if body.client_secret:
            p.client_secret_ref = f"sso:{p.id}"
        audit(db, user, "sso.provider_created", "sso_provider", p.id, name=p.name, kind=p.kind)  # never the secret
        db.commit()  # commit BEFORE touching the secrets store: it writes through its own connection and would otherwise wait on this transaction's lock
        if body.client_secret:
            try:
                settings.secrets.put(p.client_secret_ref, {"client_secret": body.client_secret})
            except Exception:
                db.delete(p)  # no half-configured provider (one that claims a secret it does not have)
                db.commit()
                raise
        return _sso_view(request, p)

    @app.patch("/api/v1/sso/providers/{pid}")
    def sso_update(pid: str, body: SsoProviderPatch, request: Request, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "sso.manage")
        p = _sso_own(db, user, pid)
        ch = body.model_dump(exclude_unset=True, exclude={"client_secret"})
        for k, v in ch.items():
            setattr(p, k, v)
        _sso_validate(db, p)
        if body.client_secret:
            p.client_secret_ref = p.client_secret_ref or f"sso:{p.id}"
        if {"issuer", "client_id"} & set(ch):
            p.discovery = {}
        if ch.get("enforce") and not p.enabled:
            db.rollback()
            raise err(422, "INVALID_SSO", "enable the provider before enforcing it")
        audit(db, user, "sso.provider_updated", "sso_provider", p.id, fields=sorted(ch) + (["client_secret"] if body.client_secret else []))
        db.commit()
        if body.client_secret:
            settings.secrets.put(p.client_secret_ref, {"client_secret": body.client_secret})
        return _sso_view(request, p)

    @app.delete("/api/v1/sso/providers/{pid}")
    def sso_delete(pid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "sso.manage")
        p = _sso_own(db, user, pid)
        db.query(m.UserIdentity).filter(m.UserIdentity.provider_id == p.id).delete()
        ref = p.client_secret_ref
        audit(db, user, "sso.provider_deleted", "sso_provider", p.id, name=p.name)
        db.delete(p)
        db.commit()
        if ref:
            settings.secrets.delete(ref)
        return {"ok": True}

    @app.post("/api/v1/sso/providers/{pid}/test")
    def sso_test(pid: str, request: Request, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Checks the configuration without signing anyone in: fetches and validates the discovery document (OIDC), or checks the certificates (SAML)."""
        require(db, user, "sso.manage")
        p = _sso_own(db, user, pid)
        try:
            if p.kind == "oidc":
                d = sso.discovery(p, sso_net, force=True)
                db.commit()
                return {"ok": True, "message": "discovery document is valid", "authorization_endpoint": d["authorization_endpoint"], "pkce": "S256" in (d.get("code_challenge_methods_supported") or [])}
            from cryptography import x509
            soon = [c for c in p.idp_certificates if x509.load_pem_x509_certificate(c.encode()).not_valid_after_utc < datetime.now(timezone.utc) + timedelta(days=30)]
            return {"ok": not soon, "message": f"{len(soon)} certificate(s) expire within 30 days" if soon else "certificates are valid"}
        except sso.SsoError as e:
            return {"ok": False, "message": f"{e.code}: {e.detail[:200]}"}

    # ------------------------------------------------------------------ users / environments
    @app.post("/api/v1/users", status_code=201)
    def create_user(body: UserIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        _check_password(body.password, body.email, body.display_name)
        _lic_guard(lic.check_email, db, user.org_id, settings.licence, body.email.lower())
        u = m.User(org_id=user.org_id, email=body.email.lower(), display_name=body.display_name,
                   password_hash=hash_password(body.password))
        db.add(u)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", "email already exists")
        audit(db, user, "user.create", "user", u.id)
        db.commit()
        return {"id": u.id, "email": u.email}

    def _is_admin_assignment(db: Session, role_id: str) -> bool:
        return bool(db.scalar(select(func.count()).select_from(m.RolePermission).where(m.RolePermission.role_id == role_id,
                                                                                       m.RolePermission.permission_code == "user.manage")))

    def _other_admins(db: Session, org_id: str, skip_user: str | None = None, skip_assignment: str | None = None) -> int:
        """Active users in the org holding user.manage in EVERY environment, ignoring the given user / assignment."""
        q = (select(func.count(func.distinct(m.UserRoleAssignment.user_id))).select_from(m.UserRoleAssignment)
             .join(m.User, m.User.id == m.UserRoleAssignment.user_id)
             .join(m.RolePermission, m.RolePermission.role_id == m.UserRoleAssignment.role_id)
             .where(m.User.org_id == org_id, m.User.is_active.is_(True), m.UserRoleAssignment.environment_id.is_(None),
                    m.RolePermission.permission_code == "user.manage"))
        if skip_user:
            q = q.where(m.User.id != skip_user)
        if skip_assignment:
            q = q.where(m.UserRoleAssignment.id != skip_assignment)
        return db.scalar(q) or 0

    def _target(db: Session, user: m.User, user_id: str) -> m.User:
        t = db.get(m.User, user_id)
        if not t or t.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "user not found")
        return t

    @app.get("/api/v1/users")
    def list_users(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        out = []
        for u in db.scalars(select(m.User).where(m.User.org_id == user.org_id).order_by(m.User.email)):
            rows = db.execute(select(m.UserRoleAssignment.id, m.Role.name, m.Environment.code).select_from(m.UserRoleAssignment)
                              .join(m.Role, m.Role.id == m.UserRoleAssignment.role_id)
                              .outerjoin(m.Environment, m.Environment.id == m.UserRoleAssignment.environment_id)
                              .where(m.UserRoleAssignment.user_id == u.id).order_by(m.Role.name)).all()
            out.append({"id": u.id, "email": u.email, "display_name": u.display_name, "is_active": u.is_active, "created_at": u.created_at.isoformat(),
                        "me": u.id == user.id, "can_sign_in_with_password": bool(u.password_hash),
                        "locked": bool(u.locked_until and u.locked_until > _naive_now()), "active_sessions": len(_live_sessions(db, u.id)),
                        "roles": [{"assignment_id": a, "role": r, "environment": e} for a, r, e in rows]})
        return {"items": out}

    @app.get("/api/v1/roles")
    def list_roles(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        desc = {p.code: p.description for p in db.scalars(select(m.Permission))}
        return {"items": [{"name": r.name, "permissions": sorted(p.permission_code for p in r.permissions)}
                          for r in db.scalars(select(m.Role).order_by(m.Role.name))],
                "permissions": [{"code": c, "description": d} for c, d in sorted(desc.items())],
                "editable": False}

    @app.patch("/api/v1/users/{user_id}")
    def patch_user(user_id: str, body: UserPatchIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        t = _target(db, user, user_id)
        t.display_name = body.display_name.strip()
        audit(db, user, "user.update", "user", t.id)
        db.commit()
        return {"ok": True}

    @app.post("/api/v1/users/{user_id}/roles", status_code=201)
    def assign_role(user_id: str, body: RoleAssignIn, user: m.User = Depends(current_user),
                    db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        target = db.get(m.User, user_id)
        role = db.scalar(select(m.Role).where(m.Role.name == body.role))
        if not target or target.org_id != user.org_id or not role:
            raise err(404, "NOT_FOUND", "user or role not found")
        env = env_by_code(db, user, body.environment) if body.environment else None
        if db.scalar(select(m.UserRoleAssignment.id).where(m.UserRoleAssignment.user_id == target.id, m.UserRoleAssignment.role_id == role.id,
                                                          m.UserRoleAssignment.environment_id.is_(None) if env is None else m.UserRoleAssignment.environment_id == env.id)):
            raise err(409, "CONFLICT", "assignment exists")  # NULL scopes are not unique in SQL, so check explicitly
        a = m.UserRoleAssignment(user_id=target.id, role_id=role.id, environment_id=env.id if env else None)
        db.add(a)
        audit(db, user, "user.role_assign", "user", target.id, env=body.environment, role=body.role)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", "assignment exists")
        return {"ok": True, "assignment_id": a.id}

    @app.delete("/api/v1/users/{user_id}/roles/{assignment_id}")
    def revoke_role(user_id: str, assignment_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        t = _target(db, user, user_id)
        a = db.get(m.UserRoleAssignment, assignment_id)
        if not a or a.user_id != t.id:
            raise err(404, "NOT_FOUND", "role assignment not found")
        if a.environment_id is None and _is_admin_assignment(db, a.role_id) and t.is_active and not _other_admins(db, user.org_id, skip_assignment=a.id):
            raise err(409, "LAST_ADMIN", "this is the last active user who can manage users; grant another person that role first")
        role, env = db.get(m.Role, a.role_id), (db.get(m.Environment, a.environment_id) if a.environment_id else None)
        db.delete(a)
        audit(db, user, "user.role_revoke", "user", t.id, env=env.code if env else None, role=role.name)
        db.commit()
        return {"ok": True}

    @app.post("/api/v1/users/{user_id}/deactivate")
    def deactivate(user_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        t = _target(db, user, user_id)
        if t.is_active and not _other_admins(db, user.org_id, skip_user=t.id) and any(
                a.environment_id is None and _is_admin_assignment(db, a.role_id)
                for a in db.scalars(select(m.UserRoleAssignment).where(m.UserRoleAssignment.user_id == t.id))):
            raise err(409, "LAST_ADMIN", "this is the last active user who can manage users")
        t.is_active = False
        _revoke_sessions(db, t.id, "deactivated")
        audit(db, user, "user.deactivate", "user", t.id)
        db.commit()
        return {"ok": True}

    @app.post("/api/v1/users/{user_id}/activate")
    def activate(user_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        t = _target(db, user, user_id)
        t.is_active = True
        audit(db, user, "user.activate", "user", t.id)
        db.commit()
        return {"ok": True}

    @app.post("/api/v1/users/{user_id}/unlock")
    def unlock_user(user_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        t = _target(db, user, user_id)
        t.failed_logins, t.locked_until = 0, None
        audit(db, user, "user.unlock", "user", t.id)
        db.commit()
        return {"ok": True}

    @app.get("/api/v1/users/{user_id}/sessions")
    def user_sessions(user_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "user.manage")
        t = _target(db, user, user_id)
        return {"items": [_session_view(s, None) for s in _live_sessions(db, t.id)]}

    @app.post("/api/v1/users/{user_id}/sessions/revoke")
    def revoke_user_sessions(user_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Sign someone out everywhere (a lost laptop, a suspected compromise)."""
        require(db, user, "user.manage")
        t = _target(db, user, user_id)
        n = _revoke_sessions(db, t.id, "ended by administrator")
        audit(db, user, "user.sessions_revoked", "user", t.id, count=n)
        db.commit()
        return {"ended": n}

    def _check_password(pw: str, email: str, name: str = "") -> None:
        bad = pwpolicy.problems(pw, email, name)
        if bad:
            raise err(422, "WEAK_PASSWORD", "the password " + "; ".join(bad))

    @app.post("/api/v1/users/{user_id}/password")
    def reset_password(user_id: str, body: PasswordIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Administrator sets a new password (e.g. forgotten). All of that user's existing sessions end."""
        require(db, user, "user.manage")
        t = _target(db, user, user_id)
        _check_password(body.password, t.email)
        t.password_hash, t.password_changed_at = hash_password(body.password), _utc().replace(tzinfo=None)
        t.failed_logins, t.locked_until = 0, None
        _revoke_sessions(db, t.id, "password reset")
        audit(db, user, "user.password_reset", "user", t.id)  # the password itself is never recorded
        db.commit()
        return {"ok": True}

    @app.post("/api/v1/auth/change-password")
    def change_password(body: ChangePasswordIn, request: Request, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        k = f"chpw|{user.id}"
        q, now = login_hits[k], time.time()
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= settings.login_attempts_per_minute:
            raise err(429, "RATE_LIMITED", "too many attempts")
        q.append(now)
        if not user.password_hash or not _vp(body.current_password, user.password_hash):
            audit(db, user, "auth.change_password_failed", "user", user.id)
            db.commit()
            raise err(403, "WRONG_PASSWORD", "the current password is not correct")
        if body.new_password == body.current_password:
            raise err(422, "WEAK_PASSWORD", "choose a different password")
        _check_password(body.new_password, user.email)
        user.password_hash = hash_password(body.new_password)
        user.password_changed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        _revoke_sessions(db, user.id, "password changed")
        audit(db, user, "auth.change_password", "user", user.id)
        out = _new_session(db, user, request, "password")
        db.commit()
        return out

    @app.get("/api/v1/environments")
    def list_envs(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        envs = db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id)).all()
        return {"items": [{"code": e.code, "name": e.name} for e in envs
                          if any(allowed(db, user, p, e.id) for p in ("flow.read", "execution.read", "connection.read"))]}

    @app.post("/api/v1/environments", status_code=201)
    def create_env(body: EnvIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "env.manage")
        _lic_guard(lic.check_environment_create, db, user.org_id, settings.licence)
        db.add(m.Environment(org_id=user.org_id, code=body.code, name=body.name))
        audit(db, user, "env.create", "environment", body.code)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", "environment exists")
        return {"code": body.code}

    # ------------------------------------------------------------------ connections
    @app.get("/api/v1/connector-types")
    def connector_types(user: m.User = Depends(current_user)):
        return {"items": [c.capabilities().model_dump() for k, c in CONNECTOR_TYPES.items() if k != "remote"]}  # "remote" is internal

    @app.post("/api/v1/connections", status_code=201)
    def create_connection(body: ConnectionIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "connection.manage")
        if body.connector_type not in CONNECTOR_TYPES or body.connector_type == "remote":
            raise err(422, "UNKNOWN_CONNECTOR", f"unknown connector type '{body.connector_type}'")
        _lic_guard(lic.check_connector, db, user.org_id, settings.licence, body.connector_type, "create this connection")
        c = m.Connection(org_id=user.org_id, code=body.code, name=body.name, connector_type=body.connector_type)
        db.add(c)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", "connection code exists")
        audit(db, user, "connection.create", "connection", c.code)
        db.commit()
        return {"code": c.code}

    @app.get("/api/v1/connections")
    def list_connections(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "connection.read")
        out = []
        for c in db.scalars(select(m.Connection).where(m.Connection.org_id == user.org_id)):
            envs = db.execute(select(m.Environment.code, m.ConnectionEnvConfig)
                              .join(m.ConnectionEnvConfig, m.ConnectionEnvConfig.environment_id == m.Environment.id)
                              .where(m.ConnectionEnvConfig.connection_id == c.id)).all()
            out.append({"code": c.code, "name": c.name, "connector_type": c.connector_type,
                        "environments": [{"environment": e, "settings": cfg.settings, "has_secret": bool(cfg.secret_ref), "agent_id": cfg.agent_id,
                                          "agent_name": (db.get(m.SecureAgent, cfg.agent_id).name if cfg.agent_id else None),
                                          "secret_refs": cfg.secret_refs or {},
                                          "status": cfg.status, "last_tested_at": cfg.last_tested_at} for e, cfg in envs
                                         if allowed(db, user, "connection.read", cfg.environment_id)]})
        return {"items": out}

    @app.put("/api/v1/connections/{code}/environments/{env_code}")
    def put_conn_env(code: str, env_code: str, body: ConnectionEnvIn, user: m.User = Depends(current_user),
                     db: Session = Depends(get_db)):
        env = env_by_code(db, user, env_code)
        require(db, user, "connection.manage", env)
        conn = db.scalar(select(m.Connection).where(m.Connection.org_id == user.org_id, m.Connection.code == code))
        if not conn:
            raise err(404, "NOT_FOUND", "connection not found")
        reserved = [k for k in body.settings if str(k).startswith("_")]
        if reserved:
            raise err(422, "RESERVED_SETTING", f"setting names starting with '_' are reserved for the server: {reserved}")
        bad = [k for k in body.settings if looks_secret(k)]
        if bad:
            raise err(422, "SECRET_IN_SETTINGS", f"put {bad} under 'secrets', not 'settings'")
        if conn.connector_type == "database" and not body.agent_id:  # address problems (bad JDBC URL, password inside a URL, unknown TNS alias) at SAVE time
            from udi.connectors.database import spec as dbspec  # (for an agent-bound connection, files such as tnsnames.ora live on the agent: it judges them)
            try:
                dbspec.build(body.settings)
            except ConnectorError as e:
                raise err(422, "INVALID_CONFIG", str(e)) from e
        cfg = db.scalar(select(m.ConnectionEnvConfig).where(m.ConnectionEnvConfig.connection_id == conn.id,
                                                            m.ConnectionEnvConfig.environment_id == env.id))
        if not cfg:
            cfg = m.ConnectionEnvConfig(connection_id=conn.id, environment_id=env.id)
            db.add(cfg)
        cfg.settings, cfg.status = body.settings, "UNTESTED"
        if body.agent_id:
            ag = db.get(m.SecureAgent, body.agent_id)
            if not ag or ag.org_id != user.org_id or ag.status != "ACTIVE":
                raise err(422, "INVALID_AGENT", "that Secure Agent does not exist, is revoked, or belongs to another organization")
            if body.secrets:
                raise err(422, "AGENT_SECRETS_LOCAL", "credentials for an agent-bound connection stay on the agent: send secret_refs (names), not secrets")
            for k, ref in body.secret_refs.items():
                if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,100}", ref) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", k):
                    raise err(422, "INVALID_SECRET_REF", f"invalid secret reference for '{k}'")
            cfg.agent_id, cfg.secret_refs = body.agent_id, dict(body.secret_refs)
            if cfg.secret_ref:  # moving a connection to an agent: drop any cloud-stored secrets
                settings.secrets.put(cfg.secret_ref, {})
                cfg.secret_ref = None
        else:
            if body.secret_refs:
                raise err(422, "INVALID_SECRET_REF", "secret_refs only apply to connections bound to a Secure Agent")
            cfg.agent_id, cfg.secret_refs = None, {}
        if body.secrets:
            cfg.secret_ref = f"{user.org_id}/{conn.code}/{env.code}"
            settings.secrets.put(cfg.secret_ref, body.secrets)
        audit(db, user, "connection.configure", "connection", conn.code, env=env.code,
              secret_keys=sorted(body.secrets))  # key names only, never values
        db.commit()
        return {"ok": True, "has_secret": bool(cfg.secret_ref)}

    def _open(db, user, code, env_code):
        env = env_by_code(db, user, env_code)
        conn = db.scalar(select(m.Connection).where(m.Connection.org_id == user.org_id, m.Connection.code == code))
        if not conn:
            raise err(404, "NOT_FOUND", "connection not found")
        cfg = db.scalar(select(m.ConnectionEnvConfig).where(m.ConnectionEnvConfig.connection_id == conn.id,
                                                            m.ConnectionEnvConfig.environment_id == env.id))
        if not cfg:
            raise err(404, "NOT_CONFIGURED", f"connection not configured for {env.code}")
        _lic_guard(lic.check_connector, db, user.org_id, settings.licence, conn.connector_type, "use this connection")
        try:
            return env, cfg, build_registry(db, user, env, True).open(code)
        except ConnectorError as e:
            raise err(422, e.code, str(e)) from e

    @app.post("/api/v1/connections/{code}/test")
    def test_conn(code: str, environment: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, environment)
        require(db, user, "connection.manage", env)
        env, cfg, c = _open(db, user, code, environment)
        try:
            c.test_connection()
            cfg.status, ok, msg = "HEALTHY", True, "ok"
        except ConnectorError as e:
            cfg.status, ok, msg = "FAILED", False, f"{e.code}: {e}"
        finally:
            c.close()
        cfg.last_tested_at = _utc()
        audit(db, user, "connection.test", "connection", code, env=environment, ok=ok)
        db.commit()
        if not ok:  # after the commit: the notifier uses its own session
            notify(store_engine, org_id=user.org_id, event="connector.failure", env_code=env.code, flow_code=None,
                   dedupe_key=f"conntest:{code}:{env.code}:{int(time.time() // 60)}",
                   payload=simple_payload("connector.failure", "error", f"Connection test failed: {code} ({env.code})",
                                          [["Connection", code], ["Environment", env.code]], [msg]))
        return {"ok": ok, "message": msg}

    @app.post("/api/v1/connections/{code}/discover")
    def discover(code: str, body: DiscoverIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, body.environment)
        require(db, user, "flow.design", env)
        env, cfg, c = _open(db, user, code, body.environment)
        try:
            return c.discover_schema(body.object, body.options).model_dump()
        except ConnectorError as e:
            raise err(422, e.code, str(e)) from e
        finally:
            c.close()

    # --- database helpers for the designer: object picker and "test query"
    def _db_conn(db, user, code, environment, perm):
        env = env_by_code(db, user, environment)
        require(db, user, perm, env)
        env, cfg, c = _open(db, user, code, environment)
        if not callable(getattr(c, "list_objects", None)):
            c.close()
            raise err(422, "UNSUPPORTED", "this connection cannot list its tables or files (type the name instead)")
        return env, c

    @app.get("/api/v1/connections/{code}/objects")
    def db_objects(code: str, environment: str, kind: Optional[str] = None, schema: Optional[str] = None, search: str = "", limit: int = 500,
                   user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Tables and views (database connections) or files (CSV / JSON / Excel / XML folders): names only, for the designer's pickers. Needs flow.design in that environment."""
        env, c = _db_conn(db, user, code, environment, "flow.design")
        try:
            describe = getattr(c, "describe", None)  # database connections say where they point; file connections have no such summary
            return {"items": c.list_objects(kind, schema, search, limit), "connection": describe()["describe"] if callable(describe) else None}
        except ConnectorError as e:
            raise err(422, e.code, str(e)) from e
        finally:
            c.close()

    @app.post("/api/v1/connections/{code}/query-test")
    def db_query_test(code: str, body: QueryTestIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Runs a source definition (table, view or read-only SQL) and returns its columns, the first rows and warnings. Rows are real data, so this needs
        data.preview in the environment (the same as previewing a flow step)."""
        env, c = _db_conn(db, user, code, body.environment, "data.preview")
        if not callable(getattr(c, "columns_of", None)):  # only database connections can run a query
            c.close()
            raise err(422, "UNSUPPORTED", "this connection is not a database connection")
        try:
            cols = c.columns_of(body.object, body.options)
            sql, params, warnings = c.source_sql(body.object, body.options)
            rows: list[dict] = []
            for b in c.read(body.object, batch_size=body.limit, options=body.options):
                rows.extend(b.records)
                if len(rows) >= body.limit:
                    break
            audit(db, user, "connection.query_test", "connection", code, env=env.code, kind="query" if body.options.get("query") else "object", rows=len(rows[:body.limit]))
            db.commit()
            return {"columns": [x.view() for x in cols], "rows": rows[:body.limit], "truncated": len(rows) >= body.limit, "warnings": warnings}
        except ConnectorError as e:
            raise err(422, e.code, str(e)) from e
        finally:
            c.close()

    # ------------------------------------------------------------------ flows
    def _template_refs(db: Session, user: m.User, definition: dict) -> list[dict]:
        """Every template_ref on a map node must name an existing template version. Returns provenance for the audit record
        (including whether the node's mappings were edited after the template was applied)."""
        out, bad = [], []
        for r in mt.refs_in(definition):
            t = db.scalar(select(m.MappingTemplate).where(m.MappingTemplate.org_id == user.org_id, m.MappingTemplate.code == r["code"])) if isinstance(r["code"], str) else None
            v = db.scalar(select(m.MappingTemplateVersion).where(m.MappingTemplateVersion.template_id == t.id,
                                                                m.MappingTemplateVersion.version == r["version"])) if t and isinstance(r["version"], int) else None
            if not v:
                bad.append(f"node '{r['node']}' uses mapping template '{r['code']}' v{r['version']}, which does not exist")
                continue
            out.append({"node": r["node"], "template": t.code, "version": v.version, "modified": mt.checksum(r["mappings"], r["keep_unmapped"]) != v.checksum})
        if bad:
            raise HTTPException(422, detail={"code": "UNKNOWN_TEMPLATE", "message": "; ".join(bad)})
        return out

    # ------------------------------------------------------------------ mapping templates
    def _tpl(db: Session, user: m.User, code: str) -> m.MappingTemplate:
        t = db.scalar(select(m.MappingTemplate).where(m.MappingTemplate.org_id == user.org_id, m.MappingTemplate.code == code))
        if not t:
            raise err(404, "NOT_FOUND", f"mapping template '{code}' not found")
        return t

    def _tpl_versions(db: Session, t: m.MappingTemplate) -> list[m.MappingTemplateVersion]:
        return list(db.scalars(select(m.MappingTemplateVersion).where(m.MappingTemplateVersion.template_id == t.id).order_by(m.MappingTemplateVersion.version)))

    def _tpl_norm(mappings) -> list[dict]:
        try:
            return mt.normalise(mappings)
        except mt.TemplateInvalid as e:
            raise HTTPException(422, detail={"code": "TEMPLATE_INVALID", "message": "; ".join(e.problems[:5]), "problems": e.problems})

    def _tpl_usage(db: Session, user: m.User, code: str) -> list[dict]:
        """Flows whose LATEST version (draft or published) references the template, and which version it pins."""
        out = []
        for f in db.scalars(select(m.Flow).where(m.Flow.org_id == user.org_id)):
            for v in db.scalars(select(m.FlowVersion).where(m.FlowVersion.flow_id == f.id).order_by(m.FlowVersion.version.desc()).limit(1)):
                for r in mt.refs_in(v.definition):
                    if r["code"] == code:
                        out.append({"flow": f.code, "flow_version": v.version, "flow_status": v.status, "node": r["node"], "template_version": r["version"]})
        return out

    def _tpl_view(db: Session, user: m.User, t: m.MappingTemplate, detail: bool = False) -> dict:
        vs = _tpl_versions(db, t)
        last = vs[-1]
        out = {"code": t.code, "name": t.name, "description": t.description, "archived": t.archived, "latest_version": last.version,
               "mapping_count": len(last.mappings), "updated_at": last.created_at.isoformat(), "requires_fields": mt.required_fields(last.mappings)}
        usage = _tpl_usage(db, user, t.code)
        out["used_by"] = len(usage)
        if detail:
            out["usage"] = usage
            out["versions"] = [{"version": v.version, "mappings": v.mappings, "keep_unmapped": v.keep_unmapped, "checksum": v.checksum, "notes": v.notes,
                                "created_at": v.created_at.isoformat(), "created_by": (db.get(m.User, v.created_by).email if db.get(m.User, v.created_by) else "?"),
                                "diff": mt.diff(vs[i - 1].mappings, v.mappings) if i else None} for i, v in enumerate(vs)]
        return out

    def _tpl_create(db: Session, user: m.User, code: str, name: str, description: str, mappings, keep: bool, notes: str) -> m.MappingTemplate:
        if not mt.CODE_RE.match(code):
            raise err(422, "INVALID_CODE", "code: 2-64 characters, lowercase letters, digits, - and _, starting with a letter")
        norm = _tpl_norm(mappings)
        t = m.MappingTemplate(org_id=user.org_id, code=code, name=name.strip(), description=description.strip(), created_by=user.id)
        db.add(t)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", f"a mapping template with code '{code}' already exists")
        db.add(m.MappingTemplateVersion(template_id=t.id, version=1, mappings=norm, keep_unmapped=keep, checksum=mt.checksum(norm, keep), notes=notes.strip(), created_by=user.id))
        audit(db, user, "template.create", "mapping_template", code, version=1, mappings=len(norm))
        db.commit()
        return t

    @app.post("/api/v1/mapping-templates", status_code=201)
    def create_template(body: MapTemplateIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.design")
        t = _tpl_create(db, user, body.code, body.name, body.description, body.mappings, body.keep_unmapped, body.notes)
        return _tpl_view(db, user, t, True)

    @app.get("/api/v1/mapping-templates")
    def list_templates(include_archived: bool = False, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        q = select(m.MappingTemplate).where(m.MappingTemplate.org_id == user.org_id).order_by(m.MappingTemplate.code)
        if not include_archived:
            q = q.where(m.MappingTemplate.archived.is_(False))
        return {"items": [_tpl_view(db, user, t) for t in db.scalars(q)]}

    @app.post("/api/v1/mapping-templates/test")
    def test_template(body: TemplateTestIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.design")
        norm = _tpl_norm(body.mappings)
        try:
            return mt.sample_run(norm, body.keep_unmapped, body.rows)
        except mt.TemplateInvalid as e:
            raise HTTPException(422, detail={"code": "TEMPLATE_INVALID", "message": str(e)})

    @app.post("/api/v1/mapping-templates/import", status_code=201)
    def import_template(body: TemplateImportIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.design")
        d = body.document
        if d.get("format") != mt.FORMAT:
            raise err(422, "INVALID_DOCUMENT", f"not a UDI mapping template export (expected format '{mt.FORMAT}')")
        t = _tpl_create(db, user, body.code or str(d.get("code", "")), str(d.get("name", ""))[:200] or "Imported template", str(d.get("description", "")),
                        d.get("mappings"), bool(d.get("keep_unmapped", False)), "imported")
        audit(db, user, "template.import", "mapping_template", t.code)
        db.commit()
        return _tpl_view(db, user, t, True)

    @app.get("/api/v1/mapping-templates/{code}")
    def get_template(code: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        return _tpl_view(db, user, _tpl(db, user, code), True)

    @app.post("/api/v1/mapping-templates/{code}/versions", status_code=201)
    def new_template_version(code: str, body: TemplateVersionIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.design")
        t = _tpl(db, user, code)
        norm = _tpl_norm(body.mappings)
        last = _tpl_versions(db, t)[-1]
        cs = mt.checksum(norm, body.keep_unmapped)
        if cs == last.checksum:
            raise err(409, "NO_CHANGE", f"identical to v{last.version}; nothing to save")
        db.add(m.MappingTemplateVersion(template_id=t.id, version=last.version + 1, mappings=norm, keep_unmapped=body.keep_unmapped, checksum=cs,
                                        notes=body.notes.strip(), created_by=user.id))
        audit(db, user, "template.new_version", "mapping_template", code, version=last.version + 1, **mt.diff(last.mappings, norm))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", "someone saved a new version at the same time; reload and retry")
        return _tpl_view(db, user, t, True)

    @app.post("/api/v1/mapping-templates/{code}/archive")
    def archive_template(code: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.design")
        t = _tpl(db, user, code)
        t.archived = True
        audit(db, user, "template.archive", "mapping_template", code)
        db.commit()
        return {"code": code, "archived": True}

    @app.post("/api/v1/mapping-templates/{code}/unarchive")
    def unarchive_template(code: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.design")
        t = _tpl(db, user, code)
        t.archived = False
        audit(db, user, "template.unarchive", "mapping_template", code)
        db.commit()
        return {"code": code, "archived": False}

    @app.get("/api/v1/mapping-templates/{code}/versions/{version}/export")
    def export_template(code: str, version: int, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        t = _tpl(db, user, code)
        v = next((x for x in _tpl_versions(db, t) if x.version == version), None)
        if not v:
            raise err(404, "NOT_FOUND", "version not found")
        audit(db, user, "template.export", "mapping_template", code, version=version)
        db.commit()
        return {"format": mt.FORMAT, "code": t.code, "name": t.name, "description": t.description, "version": v.version,
                "keep_unmapped": v.keep_unmapped, "mappings": v.mappings, "checksum": v.checksum}

    @app.post("/api/v1/flows", status_code=201)
    def create_flow(body: FlowIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.design")
        parse_def(body.definition, body.code)
        f = m.Flow(org_id=user.org_id, code=body.code, name=body.name, created_by=user.id)
        db.add(f)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", "flow code exists")
        db.add(m.FlowVersion(flow_id=f.id, version=1, status="DRAFT", definition=body.definition, created_by=user.id))
        audit(db, user, "flow.create", "flow", f.code)
        db.commit()
        return {"code": f.code, "version": 1, "status": "DRAFT"}

    @app.get("/api/v1/flows")
    def list_flows(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        # ONE query (was one per flow, and it loaded every latest version's whole definition just to read two columns)
        latest = select(m.FlowVersion.flow_id.label("fid"), func.max(m.FlowVersion.version).label("v")).group_by(m.FlowVersion.flow_id).subquery()
        rows = db.execute(select(m.Flow.code, m.Flow.name, m.FlowVersion.version, m.FlowVersion.status).join(latest, latest.c.fid == m.Flow.id)
                          .join(m.FlowVersion, (m.FlowVersion.flow_id == m.Flow.id) & (m.FlowVersion.version == latest.c.v)).where(m.Flow.org_id == user.org_id)
                          .order_by(m.Flow.code)).all()
        return {"items": [{"code": c, "name": n, "latest_version": v, "latest_status": s} for c, n, v, s in rows]}

    @app.get("/api/v1/flows/{code}/versions")
    def versions(code: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        f = get_flow(db, user, code)
        vs = db.scalars(select(m.FlowVersion).where(m.FlowVersion.flow_id == f.id).order_by(m.FlowVersion.version))
        return {"items": [{"version": v.version, "status": v.status, "checksum": v.checksum,
                           "definition": v.definition} for v in vs]}

    @app.put("/api/v1/flows/{code}/draft")
    def save_draft(code: str, body: DraftIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.design")
        f = get_flow(db, user, code)
        parse_def(body.definition, code)
        _template_refs(db, user, body.definition)
        latest = db.scalars(select(m.FlowVersion).where(m.FlowVersion.flow_id == f.id)
                            .order_by(m.FlowVersion.version.desc())).first()
        if latest.status == "DRAFT":
            if _checksum(latest.definition) != _checksum(body.definition):  # a real change voids any open publish approval request
                for rid in appr.cancel_for_draft_edit(db, latest.id):
                    audit(db, user, "approval.cancel", "approval", rid, kind="publish", reason="draft edited")
            latest.definition = body.definition
            n = latest.version
        else:  # published versions are never edited: start a new draft
            n = latest.version + 1
            db.add(m.FlowVersion(flow_id=f.id, version=n, status="DRAFT", definition=body.definition,
                                 created_by=user.id))
        audit(db, user, "flow.save_draft", "flow", code, version=n)
        db.commit()
        return {"code": code, "version": n, "status": "DRAFT"}

    def _latest(db, f, version: int | None = None) -> m.FlowVersion:
        q = select(m.FlowVersion).where(m.FlowVersion.flow_id == f.id)
        q = q.where(m.FlowVersion.version == version) if version else q.order_by(m.FlowVersion.version.desc())
        v = db.scalars(q).first()
        if not v:
            raise err(404, "NOT_FOUND", "version not found")
        return v

    @app.post("/api/v1/flows/mapping-suggestions")
    def mapping_suggestions(body: SuggestIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Suggest source -> target mappings from two field lists. Pure: reads no data and uses no connection, so it needs
        only the right to design flows (in any scope). The field lists come from the caller (the designer's schema discovery)."""
        require_any(db, user, "flow.design")
        for side in (body.source_fields, body.target_fields):
            for f in side:
                n = f.get("name")
                if not isinstance(n, str) or not n or len(n) > 200 or not isinstance(f.get("type", "string"), str) or len(str(f.get("type", ""))) > 100:
                    raise err(422, "INVALID_FIELD", "each field needs a name (1-200 characters) and an optional type text")
        return sugg.suggest(body.source_fields, body.target_fields, body.existing)

    preview_hits: dict[str, deque] = defaultdict(deque)

    @app.post("/api/v1/flows/preview")
    def preview(body: PreviewIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, body.environment)
        require(db, user, "data.preview", env)  # previews show real data: environment-scoped permission
        q, now = preview_hits[user.id], time.time()
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= settings.previews_per_minute:
            raise err(429, "RATE_LIMITED", "too many previews; wait a moment")
        q.append(now)
        flow = parse_def(body.definition, body.flow or "preview")
        for t in sorted(lic.flow_connector_types(db, user.org_id, body.definition)):
            _lic_guard(lic.check_connector, db, user.org_id, settings.licence, t, "preview this integration")
        reg = build_registry(db, user, env, True)
        db.commit()  # release the read transaction before touching external systems
        try:
            res = preview_node(flow, reg, body.node, limit=body.limit, source_rows=body.source_rows)
        except PreviewInvalid as e:
            raise HTTPException(422, detail={"code": "PREVIEW_INVALID", "message": str(e), "problems": e.problems})
        audit(db, user, "flow.preview", "flow", body.flow or "(unsaved)", env=env.code, node=body.node,
              rows_returned=res.rows_returned, rejected=res.rejected,
              sources={k: {"rows_read": v["rows_read"], "truncated": v["truncated"]} for k, v in res.sources.items()})
        db.commit()  # the audit record never contains row data
        return dataclasses.asdict(res)

    @app.post("/api/v1/flows/{code}/validate")
    def validate(code: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        f = get_flow(db, user, code)
        v = _latest(db, f)
        problems = validate_flow(parse_def(v.definition, code), build_registry(db, user, None, False))
        return {"version": v.version, "valid": not problems, "problems": problems}

    @app.post("/api/v1/flows/{code}/publish")
    def publish(code: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.publish")
        f = get_flow(db, user, code)
        v = _latest(db, f)
        if v.status != "DRAFT":
            raise err(409, "NOT_DRAFT", "latest version is already published; save a new draft first")
        problems = validate_flow(parse_def(v.definition, code), build_registry(db, user, None, False))
        if problems:
            raise HTTPException(422, detail={"code": "FLOW_INVALID", "message": "; ".join(problems)})
        refs = _template_refs(db, user, v.definition)
        try:  # the policy (if any) is checked and the approval consumed in THIS transaction: one approval, one publish
            used = appr.consume_for_publish(db, org_id=user.org_id, version=v, checksum=_checksum(v.definition), user=user)
        except appr.ApprovalError as e:
            db.commit()  # keep lazy expiry
            raise HTTPException(e.status, detail={"code": e.code, "message": e.message, **e.extra})
        v.status, v.checksum, v.published_by, v.published_at = "PUBLISHED", _checksum(v.definition), user.id, _utc()
        audit(db, user, "flow.publish", "flow", code, version=v.version, checksum=v.checksum, **({"templates": refs} if refs else {}),
              **({"approval_request": used.id} if used else {}))
        db.commit()
        return {"code": code, "version": v.version, "status": "PUBLISHED", "checksum": v.checksum}

    def _order_gate(db: Session, org_id: str, v: m.FlowVersion, env: m.Environment) -> None:
        """The promotion path: a stage only receives a version already deployed to the stage before it (and, if the path says so, proven there)."""
        path = promo.get_path(db, org_id)
        pre = promo.predecessor(path["stages"], env.code)
        if not pre:
            return
        pre_env = db.scalar(select(m.Environment).where(m.Environment.org_id == org_id, m.Environment.code == pre))
        if pre_env and not promo.deployed_ever(db, v.id, pre_env.id):
            raise err(409, "PROMOTION_ORDER", f"version {v.version} must be deployed to {pre} first")
        if pre_env and path["require_successful_run"]:
            flow = db.get(m.Flow, v.flow_id)
            if not exec_store().has_success(org_id, flow.code, v.version, pre):
                raise err(409, "PROMOTION_NOT_PROVEN", f"version {v.version} must run successfully in {pre} before it can go to {env.code}")

    def _record_deployment(db: Session, v: m.FlowVersion, env: m.Environment, user: m.User, *, via: str, rollback: bool, note: str, used) -> m.FlowDeployment:
        path = promo.get_path(db, user.org_id)
        pre = promo.predecessor(path["stages"], env.code)
        pre_env = db.scalar(select(m.Environment).where(m.Environment.org_id == user.org_id, m.Environment.code == pre)) if pre else None
        d = m.FlowDeployment(flow_version_id=v.id, environment_id=env.id, deployed_by=user.id, via=via, from_environment_id=pre_env.id if pre_env else None,
                             rollback=rollback, note=note.strip(), approval_request_id=used.id if used else None)
        db.add(d)
        return d

    @app.post("/api/v1/flows/{code}/versions/{version}/deployments", status_code=201)
    def deploy(code: str, version: int, body: DeployIn, user: m.User = Depends(current_user),
               db: Session = Depends(get_db)):
        env = env_by_code(db, user, body.environment)
        require(db, user, "flow.deploy", env)
        f = get_flow(db, user, code)
        v = _latest(db, f, version)
        if v.status != "PUBLISHED":
            raise err(409, "NOT_PUBLISHED", "only published versions can be deployed")
        _lic_guard(lic.require_active, db, user.org_id, settings.licence, "deploy")
        _order_gate(db, user.org_id, v, env)
        try:
            used = appr.consume_for_deploy(db, org_id=user.org_id, version=v, env=env, user=user)
        except appr.ApprovalError as e:
            db.commit()  # keep lazy expiry
            raise HTTPException(e.status, detail={"code": e.code, "message": e.message, **e.extra})
        rb = promo.is_rollback(db, v, env.id)
        _record_deployment(db, v, env, user, via="deploy", rollback=rb, note="", used=used)
        audit(db, user, "flow.deploy", "flow", code, env=env.code, version=version, **({"approval_request": used.id} if used else {}), **({"rollback": True} if rb else {}))
        db.commit()
        return {"flow": code, "version": version, "environment": env.code}

    # ------------------------------------------------------------------ promotion
    def _visible_envs(db: Session, user: m.User) -> list[m.Environment]:
        envs = db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id)).all()
        return [e for e in envs if any(allowed(db, user, p, e.id) for p in ("flow.read", "execution.read", "connection.read"))]

    @app.get("/api/v1/promotion-path")
    def get_promotion_path(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        p = promo.get_path(db, user.org_id)
        return {**p, "can_manage": allowed(db, user, "env.manage", None),
                "environments": sorted(e.code for e in db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id)))}

    @app.put("/api/v1/promotion-path")
    def set_promotion_path(body: PromotionPathIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "env.manage")  # org-level: held in every environment
        existing = {e.code for e in db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id))}
        stages = [s.strip() for s in body.stages]
        if len(set(stages)) != len(stages):
            raise err(422, "INVALID_PATH", "each environment may appear once")
        unknown = [s for s in stages if s not in existing]
        if unknown:
            raise err(422, "INVALID_PATH", f"unknown environment(s): {', '.join(unknown)}")
        before = promo.get_path(db, user.org_id)
        row = db.get(m.PromotionPath, user.org_id)
        if row:
            row.stages, row.require_successful_run, row.updated_by, row.updated_at = stages, body.require_successful_run, user.id, appr.now()
        else:
            db.add(m.PromotionPath(org_id=user.org_id, stages=stages, require_successful_run=body.require_successful_run, updated_by=user.id))
        audit(db, user, "promotion.path_set", "organization", user.org_id, stages=stages, previous=before["stages"], require_successful_run=body.require_successful_run)
        db.commit()
        return {**promo.get_path(db, user.org_id)}

    @app.delete("/api/v1/promotion-path")
    def reset_promotion_path(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "env.manage")
        row = db.get(m.PromotionPath, user.org_id)
        if not row:
            raise err(404, "NOT_FOUND", "the promotion path is already the default")
        db.delete(row)
        audit(db, user, "promotion.path_reset", "organization", user.org_id)
        db.commit()
        return promo.get_path(db, user.org_id)

    @app.get("/api/v1/flows/{code}/promotion")
    def promotion_preflight(code: str, version: int, environment: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Read-only readiness check for putting `version` into `environment`. Changes nothing."""
        env = env_by_code(db, user, environment)
        require(db, user, "flow.deploy", env)
        f = get_flow(db, user, code)
        v = _latest(db, f, version)
        db.commit()  # lazy approval expiry inside the check may have written
        out = promo.preflight(db, org_id=user.org_id, flow=f, version=v, env=env, licence=settings.licence, store=exec_store())
        db.commit()
        return out

    @app.post("/api/v1/flows/{code}/versions/{version}/promote", status_code=201)
    def promote(code: str, version: int, body: PromoteIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, body.environment)
        require(db, user, "flow.deploy", env)
        f = get_flow(db, user, code)
        v = _latest(db, f, version)
        pf = promo.preflight(db, org_id=user.org_id, flow=f, version=v, env=env, licence=settings.licence, store=exec_store())
        db.commit()
        if not pf["can_promote"]:
            raise HTTPException(409, detail={"code": "PROMOTION_BLOCKED", "message": "cannot promote: " + "; ".join(c["message"] for c in pf["checks"] if c["status"] == "fail"),
                                             "blockers": pf["blockers"], "checks": pf["checks"]})
        if pf["rollback"] and len(body.note.strip()) < 3:
            raise err(422, "NOTE_REQUIRED", f"this replaces v{pf['active_version']} with the older v{version}: say why")
        try:
            used = appr.consume_for_deploy(db, org_id=user.org_id, version=v, env=env, user=user)
        except appr.ApprovalError as e:
            db.commit()
            raise HTTPException(e.status, detail={"code": e.code, "message": e.message, **e.extra})
        d = _record_deployment(db, v, env, user, via="promote", rollback=pf["rollback"], note=body.note, used=used)
        audit(db, user, "flow.promote", "flow", code, env=env.code, version=version, from_environment=pf["previous_stage"], rollback=pf["rollback"],
              replaced_version=pf["active_version"], note=body.note.strip()[:300], **({"approval_request": used.id} if used else {}),
              changes={k: len(pf["changes"][k]) for k in ("added", "removed", "changed")})
        db.commit()
        return {"flow": code, "version": version, "environment": env.code, "from_environment": pf["previous_stage"], "rollback": pf["rollback"],
                "replaced_version": pf["active_version"], "deployment_id": d.id}

    @app.get("/api/v1/flows/{code}/deployments")
    def deployment_history(code: str, limit: int = 100, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        f = get_flow(db, user, code)
        vis = {e.id: e for e in _visible_envs(db, user)}
        names = {u.id: u.email for u in db.scalars(select(m.User).where(m.User.org_id == user.org_id))}
        envs = {e.id: e.code for e in db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id))}
        rows = db.execute(select(m.FlowDeployment, m.FlowVersion).join(m.FlowVersion, m.FlowVersion.id == m.FlowDeployment.flow_version_id)
                          .where(m.FlowVersion.flow_id == f.id).order_by(m.FlowDeployment.deployed_at.desc(), m.FlowVersion.version.desc())).all()
        seen: set[str] = set()
        out = []
        for d, v in rows:
            if d.environment_id not in vis:
                continue
            is_active = d.environment_id not in seen  # rows are newest-first: the first per environment is the active one
            seen.add(d.environment_id)
            out.append({"id": d.id, "version": v.version, "environment": envs[d.environment_id], "deployed_by": names.get(d.deployed_by, "?"), "deployed_at": d.deployed_at,
                        "via": d.via, "from_environment": envs.get(d.from_environment_id) if d.from_environment_id else None, "rollback": d.rollback,
                        "note": d.note, "approval_request": d.approval_request_id, "active": is_active})
        return {"items": out[:max(1, min(limit, 500))]}

    @app.get("/api/v1/flows/{code}/compare")
    def compare_versions(code: str, from_version: int, to_version: int, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        f = get_flow(db, user, code)
        a, b = _latest(db, f, from_version), _latest(db, f, to_version)
        return {"flow": code, "from": {"version": a.version, "status": a.status}, "to": {"version": b.version, "status": b.status}, **promo.diff_detail(a.definition, b.definition)}

    @app.get("/api/v1/promotions/overview")
    def promotion_overview(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Every integration x every stage: which version is ACTIVE where, and where a stage is ahead of the next one."""
        require_any(db, user, "flow.read")
        path = promo.get_path(db, user.org_id)
        vis = {e.code: e for e in _visible_envs(db, user)}
        others = sorted(c for c in vis if c not in path["stages"])
        cols = [c for c in path["stages"] if c in vis] + others
        names = {u.id: u.email for u in db.scalars(select(m.User).where(m.User.org_id == user.org_id))}
        items = []
        for f in db.scalars(select(m.Flow).where(m.Flow.org_id == user.org_id).order_by(m.Flow.code)):
            latest = db.scalars(select(m.FlowVersion).where(m.FlowVersion.flow_id == f.id, m.FlowVersion.status == "PUBLISHED").order_by(m.FlowVersion.version.desc())).first()
            cells = {}
            for c in cols:
                cur = promo.active(db, f.id, vis[c].id)
                cells[c] = {"version": cur[1].version, "deployed_at": cur[0].deployed_at, "by": names.get(cur[0].deployed_by, "?"), "via": cur[0].via, "rollback": cur[0].rollback} if cur else None
            pending = []
            stages = [c for c in path["stages"] if c in vis]
            for i in range(len(stages) - 1):
                a, b = cells[stages[i]], cells[stages[i + 1]]
                if a and (not b or a["version"] > b["version"]):
                    pending.append({"from": stages[i], "to": stages[i + 1], "version": a["version"], "replaces": b["version"] if b else None})
            items.append({"flow": f.code, "name": f.name, "latest_published": latest.version if latest else None, "cells": cells, "pending": pending})
        return {"stages": cols, "path": path["stages"], "require_successful_run": path["require_successful_run"], "items": items}

    # ------------------------------------------------------------------ approvals
    def _appr_raise(e: appr.ApprovalError):
        raise HTTPException(e.status, detail={"code": e.code, "message": e.message, **e.extra})

    def _appr_view(db: Session, user: m.User, r: m.ApprovalRequest, detail: bool = False) -> dict:
        v = db.get(m.FlowVersion, r.flow_version_id)
        f = db.get(m.Flow, v.flow_id)
        env = db.get(m.Environment, r.environment_id) if r.environment_id else None  # None = publish (org-level)
        env_id = env.id if env else None  # allowed(..., None) = held in ALL environments, i.e. a global grant
        names = {u.id: u.email for u in db.scalars(select(m.User).where(m.User.org_id == user.org_id))}
        decs = db.scalars(select(m.ApprovalDecision).where(m.ApprovalDecision.request_id == r.id).order_by(m.ApprovalDecision.at)).all()
        out = {"id": r.id, "action": r.action, "flow": f.code, "flow_name": f.name, "version": v.version, "environment": env.code if env else None, "status": r.status,
               "reason": r.reason, "requested_by": names.get(r.requested_by, "?"), "mine": r.requested_by == user.id,
               "required_approvals": r.required_approvals, "approvals": sum(d.decision == "APPROVE" for d in decs),
               "expires_at": r.expires_at.isoformat(), "created_at": r.created_at.isoformat(), "checksum": r.checksum,
               "can_decide": r.status == "PENDING" and r.requested_by != user.id and allowed(db, user, "approval.decide", env_id)
                             and not any(d.user_id == user.id for d in decs),
               "can_cancel": r.status in appr.LIVE and (r.requested_by == user.id or allowed(db, user, "env.manage", env_id)),
               "decisions": [{"by": names.get(d.user_id, "?"), "decision": d.decision, "comment": d.comment, "at": d.at.isoformat()} for d in decs]}
        if detail and env:
            cur = db.scalars(select(m.FlowVersion).join(m.FlowDeployment, m.FlowDeployment.flow_version_id == m.FlowVersion.id)
                             .where(m.FlowVersion.flow_id == f.id, m.FlowDeployment.environment_id == env.id)
                             .order_by(m.FlowDeployment.deployed_at.desc())).first()
            out["deployed_version"] = cur.version if cur else None
            out["diff"] = appr.definition_diff(cur.definition if cur else None, v.definition)
        elif detail:  # publish: what the draft changes relative to the last PUBLISHED version of this integration
            prev = db.scalars(select(m.FlowVersion).where(m.FlowVersion.flow_id == f.id, m.FlowVersion.status != "DRAFT", m.FlowVersion.version < v.version)
                              .order_by(m.FlowVersion.version.desc())).first()
            out["deployed_version"] = prev.version if prev else None  # field name kept for the UI: "the baseline version"
            out["diff"] = appr.definition_diff(prev.definition if prev else None, v.definition)
            out["draft"] = {"definition_checksum": _checksum(v.definition), "still_matches": v.status == "DRAFT" and _checksum(v.definition) == r.checksum}
        return out

    def _appr_notify(db: Session, user: m.User, r: m.ApprovalRequest, event: str, title: str, details: list[str]) -> None:
        v = db.get(m.FlowVersion, r.flow_version_id)
        f = db.get(m.Flow, v.flow_id)
        env = db.get(m.Environment, r.environment_id) if r.environment_id else None
        target = env.code if env else "publish"
        notify(store_engine, org_id=user.org_id, event=event, env_code=env.code if env else None, flow_code=f.code, dedupe_key=f"approval:{r.id}:{r.status}",
               payload=simple_payload(event, "info", f"{title}: {f.code} v{v.version} -> {target}",
                                      [["Integration", f"{f.code} v{v.version}"], ["Action" if not env else "Environment", target], ["Requested by", db.get(m.User, r.requested_by).email],
                                       ["Status", r.status], ["Approvals", f"{db.scalar(select(func.count()).select_from(m.ApprovalDecision).where(m.ApprovalDecision.request_id == r.id, m.ApprovalDecision.decision == 'APPROVE'))}/{r.required_approvals}"]],
                                      details))

    @app.get("/api/v1/approval-policies")
    def list_policies(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        envs = db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id).order_by(m.Environment.code)).all()
        pols = {p.environment_id: p for p in db.scalars(select(m.ApprovalPolicy).where(m.ApprovalPolicy.org_id == user.org_id))}
        pp = appr.publish_policy(db, user.org_id)
        return {"publish": {"enabled": pp is not None, "required_approvals": pp.required_approvals if pp else None,
                            "ttl_hours": pp.ttl_hours if pp else None, "can_manage": allowed(db, user, "env.manage", None)},
                "items": [{"environment": e.code, "required_approvals": pols[e.id].required_approvals if e.id in pols else None,
                           "ttl_hours": pols[e.id].ttl_hours if e.id in pols else None, "enabled": e.id in pols,
                           "can_manage": allowed(db, user, "env.manage", e.id)} for e in envs]}

    # Registered BEFORE /{env_code} so "publish" is never read as an environment code. Publishing is org-level, so
    # managing its policy needs env.manage held in every environment (a global administrator), not in one.
    @app.put("/api/v1/approval-policies/publish")
    def set_publish_policy(body: PolicyIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "env.manage")
        p = appr.publish_policy(db, user.org_id)
        if p:
            p.required_approvals, p.ttl_hours, p.updated_by, p.updated_at = body.required_approvals, body.ttl_hours, user.id, appr.now()
        else:
            db.add(m.PublishApprovalPolicy(org_id=user.org_id, required_approvals=body.required_approvals, ttl_hours=body.ttl_hours, updated_by=user.id))
        audit(db, user, "approval.publish_policy_set", "organization", user.org_id, required_approvals=body.required_approvals, ttl_hours=body.ttl_hours)
        db.commit()
        return {"enabled": True, "required_approvals": body.required_approvals, "ttl_hours": body.ttl_hours}

    @app.delete("/api/v1/approval-policies/publish")
    def delete_publish_policy(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "env.manage")
        p = appr.publish_policy(db, user.org_id)
        if not p:
            raise err(404, "NOT_FOUND", "publishing has no approval policy")
        db.delete(p)
        audit(db, user, "approval.publish_policy_removed", "organization", user.org_id)
        db.commit()
        return {"enabled": False}

    @app.put("/api/v1/approval-policies/{env_code}")
    def set_policy(env_code: str, body: PolicyIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, env_code)
        require(db, user, "env.manage", env)
        p = appr.policy_for(db, user.org_id, env.id)
        if p:
            p.required_approvals, p.ttl_hours, p.updated_by, p.updated_at = body.required_approvals, body.ttl_hours, user.id, appr.now()
        else:
            db.add(m.ApprovalPolicy(org_id=user.org_id, environment_id=env.id, action="deploy", required_approvals=body.required_approvals,
                                    ttl_hours=body.ttl_hours, updated_by=user.id))
        audit(db, user, "approval.policy_set", "environment", env.code, env=env.code, required_approvals=body.required_approvals, ttl_hours=body.ttl_hours)
        db.commit()
        return {"environment": env.code, "required_approvals": body.required_approvals, "ttl_hours": body.ttl_hours}

    @app.delete("/api/v1/approval-policies/{env_code}")
    def delete_policy(env_code: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, env_code)
        require(db, user, "env.manage", env)
        p = appr.policy_for(db, user.org_id, env.id)
        if not p:
            raise err(404, "NOT_FOUND", "no approval policy on this environment")
        db.delete(p)
        audit(db, user, "approval.policy_removed", "environment", env.code, env=env.code)
        db.commit()
        return {"environment": env.code, "enabled": False}

    @app.post("/api/v1/approvals", status_code=201)
    def request_approval(body: ApprovalRequestIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        if body.action == "publish":
            return _request_publish(body, user, db)
        if not body.environment or body.version is None:
            raise err(422, "INVALID", "deploy requests need 'environment' and 'version'")
        env = env_by_code(db, user, body.environment)
        require(db, user, "flow.deploy", env)
        f = get_flow(db, user, body.flow)
        v = _latest(db, f, body.version)
        _order_gate(db, user.org_id, v, env)
        try:
            r = appr.create_request(db, org_id=user.org_id, version=v, env=env, requester=user, reason=body.reason)
        except appr.ApprovalError as e:
            _appr_raise(e)
        audit(db, user, "approval.request", "approval", r.id, env=env.code, flow=f.code, version=v.version, required=r.required_approvals)
        db.commit()
        _appr_notify(db, user, r, "approval.requested", "Approval requested", [f"Reason: {r.reason[:300]}"])
        return _appr_view(db, user, r, True)

    def _request_publish(body: ApprovalRequestIn, user: m.User, db: Session):
        if body.environment:
            raise err(422, "INVALID", "publishing is not environment-specific: omit 'environment'")
        require_any(db, user, "flow.publish")
        f = get_flow(db, user, body.flow)
        v = _latest(db, f, body.version)
        if v.status == "DRAFT":  # approvers must never be asked to approve something publish would refuse
            problems = validate_flow(parse_def(v.definition, f.code), build_registry(db, user, None, False))
            if problems:
                raise HTTPException(422, detail={"code": "FLOW_INVALID", "message": "; ".join(problems)})
        try:
            r = appr.create_publish_request(db, org_id=user.org_id, version=v, checksum=_checksum(v.definition), requester=user, reason=body.reason)
        except appr.ApprovalError as e:
            _appr_raise(e)
        audit(db, user, "approval.request", "approval", r.id, flow=f.code, version=v.version, kind="publish", required=r.required_approvals)
        db.commit()
        _appr_notify(db, user, r, "approval.requested", "Publish approval requested", [f"Reason: {r.reason[:300]}"])
        return _appr_view(db, user, r, True)

    @app.get("/api/v1/approvals")
    def list_approvals(status: Optional[str] = None, mine: bool = False, limit: int = 100, user: m.User = Depends(current_user),
                       db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        appr.expire_stale(db, user.org_id)
        db.commit()
        q = select(m.ApprovalRequest).where(m.ApprovalRequest.org_id == user.org_id).order_by(m.ApprovalRequest.created_at.desc()).limit(max(1, min(limit, 500)))
        if status:
            q = q.where(m.ApprovalRequest.status == status.upper())
        if mine:
            q = q.where(m.ApprovalRequest.requested_by == user.id)
        return {"items": [_appr_view(db, user, r) for r in db.scalars(q)]}

    @app.get("/api/v1/approvals/{rid}")
    def get_approval(rid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        try:
            r = appr._load(db, user.org_id, rid)
        except appr.ApprovalError as e:
            _appr_raise(e)
        db.commit()
        return _appr_view(db, user, r, True)

    def _decide(rid: str, decision: str, body: DecisionIn, user: m.User, db: Session):
        r0 = db.get(m.ApprovalRequest, rid)
        if not r0 or r0.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "approval request not found")
        can = allowed(db, user, "approval.decide", r0.environment_id)  # publish (no environment): only a global grant counts
        if decision == "REJECT" and not body.comment.strip():
            raise err(422, "COMMENT_REQUIRED", "say why you are rejecting")
        cur = None
        if r0.action == "publish":
            v0 = db.get(m.FlowVersion, r0.flow_version_id)
            cur = _checksum(v0.definition)
        try:
            r = appr.decide(db, org_id=user.org_id, rid=rid, user=user, decision=decision, comment=body.comment, can_decide=can, current_checksum=cur)
        except appr.ApprovalError as e:
            _appr_raise(e)
        env = db.get(m.Environment, r.environment_id) if r.environment_id else None
        audit(db, user, f"approval.{decision.lower()}", "approval", r.id, env=env.code if env else None, status=r.status, kind=r.action)
        db.commit()
        if r.status in ("APPROVED", "REJECTED"):
            _appr_notify(db, user, r, "approval.decided", "Approval " + r.status.lower(), [f"{user.email}: {body.comment[:300]}"] if body.comment else [])
        return _appr_view(db, user, r, True)

    @app.post("/api/v1/approvals/{rid}/approve")
    def approve(rid: str, body: DecisionIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        return _decide(rid, "APPROVE", body, user, db)

    @app.post("/api/v1/approvals/{rid}/reject")
    def reject(rid: str, body: DecisionIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        return _decide(rid, "REJECT", body, user, db)

    @app.post("/api/v1/approvals/{rid}/cancel")
    def cancel_approval(rid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        r0 = db.get(m.ApprovalRequest, rid)
        if not r0 or r0.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "approval request not found")
        try:
            r = appr.cancel(db, org_id=user.org_id, rid=rid, user=user, is_admin=allowed(db, user, "env.manage", r0.environment_id))
        except appr.ApprovalError as e:
            _appr_raise(e)
        audit(db, user, "approval.cancel", "approval", r.id, env=db.get(m.Environment, r.environment_id).code if r.environment_id else None, kind=r.action)
        db.commit()
        _appr_notify(db, user, r, "approval.decided", "Approval cancelled", [])
        return _appr_view(db, user, r, True)

    # ------------------------------------------------------------------ executions
    def _start_error(e: StartError) -> HTTPException:
        status = {"FLOW_INVALID": 422, "UNKNOWN_TARGET": 422, "LICENCE_REQUIRED": 403, "LICENCE_LIMIT": 403,
                  "LICENCE_CONNECTOR": 403}.get(e.code, 409)
        return err(status, e.code, e.message)

    @app.post("/api/v1/executions", status_code=202)
    def execute(body: ExecuteIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, body.environment)
        require(db, user, "flow.execute", env)
        f = get_flow(db, user, body.flow)
        _latest(db, f, body.version)  # 404 if that version does not exist
        store = exec_store()
        try:
            run_id = start_execution(db, store=store, secrets=settings.secrets, enqueue=enqueue, org_id=user.org_id,
                                     flow=f, env=env, version=body.version, actor_id=user.id, source="manual", licence=settings.licence)
        except StartError as e:
            raise _start_error(e) from e
        return _run_view(store, run_id)

    def _run_view(store: Store, run_id: str) -> dict:
        run = store.run_info(run_id)
        return {"id": run_id, "status": run["status"], "error": run["error"],
                "targets": _targets(store.target_status(run_id))}

    def _targets(t: dict) -> dict:
        return {k: {"status": v["status"], "records_written": v["records_written"],
                    "records_failed": v["records_failed"], "attempts": v["attempts"], "error": v["error"]}
                for k, v in t.items()}

    @app.get("/api/v1/executions")
    def list_executions(limit: int = 50, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        envs = {e.code: e for e in db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id))}
        agents = {a.id: a.name for a in db.scalars(select(m.SecureAgent).where(m.SecureAgent.org_id == user.org_id))}
        scopes = [e for (e,) in db.execute(select(m.UserRoleAssignment.environment_id).join(m.RolePermission, m.RolePermission.role_id == m.UserRoleAssignment.role_id)
                                           .where(m.UserRoleAssignment.user_id == user.id, m.RolePermission.permission_code == "execution.read")).all()]  # once, not per row
        out = []
        for r in exec_store().list_runs(user.org_id, min(max(limit, 1), 200)):
            e = envs.get(r["environment_code"])
            if e and any(s is None or s == e.id for s in scopes):
                out.append({"agent": agents.get(r.get("agent_id")), "id": r["id"], "flow": r["flow_code"], "version": r["flow_version"],
                            "status": r["status"], "environment": e.code, "started_at": r["started_at"],
                            "finished_at": r["finished_at"]})
        return {"items": out}

    @app.get("/api/v1/executions/{run_id}")
    def get_execution(run_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        store = exec_store()
        run = store.run_info(run_id)
        env = run_env(db, user, run)
        require(db, user, "execution.read", env)
        if run.get("agent_id") and agent_exec.sweep(store_engine, store, stale_seconds=settings.agent_run_stale_seconds, run_id=run_id):
            notify_execution_finished(store_engine, store, run_id, settings.public_url)  # an agent that went silent: failed here, resumable with Retry
            run = store.run_info(run_id)
        ag = db.get(m.SecureAgent, run["agent_id"]) if run.get("agent_id") else None
        return {"agent": {"id": ag.id, "name": ag.name} if ag else None, "id": run_id, "flow": run["flow_code"], "version": run["flow_version"], "status": run["status"],
                "environment": env.code, "error": run["error"], "started_at": run["started_at"],
                "finished_at": run["finished_at"],
                # a request is "pending" only while a worker has yet to act on it
                "pause_requested": run["control"] == "PAUSE" and run["status"] in ("QUEUED", "RUNNING"),
                "cancel_requested": run["control"] == "CANCEL" and run["status"] in ("QUEUED", "RUNNING"), "targets": _targets(store.target_status(run_id))}

    @app.get("/api/v1/executions/{run_id}/errors")
    def get_errors(run_id: str, target: Optional[str] = None, user: m.User = Depends(current_user),
                   db: Session = Depends(get_db)):
        store = exec_store()
        env = run_env(db, user, store.run_info(run_id))
        require(db, user, "execution.read", env)
        full = allowed(db, user, "execution.view_payload", env.id)
        items = []
        for e in store.errors_for(run_id, target):
            p = json.loads(e["payload"]) if e["payload"] else None
            items.append({**{k: e[k] for k in ("target_id", "node_id", "record_key", "field", "code",
                                               "severity", "message", "chunk_seq")},
                          "payload": p if full else mask_payload(p)})
        run = store.run_info(run_id)
        return {"items": items, "payload_masked": not full, "on_agent": bool(run and run.get("agent_id"))}

    TERMINAL = ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED")

    def _controlled(db, user, run_id):
        store = exec_store()
        run = store.run_info(run_id)
        env = run_env(db, user, run)
        require(db, user, "flow.execute", env)
        return store, run, env

    @app.post("/api/v1/executions/{run_id}/retry", status_code=202)
    def retry(run_id: str, body: RetryIn = RetryIn(), user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        store, run, env = _controlled(db, user, run_id)
        try:
            todo = retry_run(store, lambda rid, t: enqueue(rid, t), org_id=user.org_id, run_id=run_id,
                             env_code=env.code, targets=body.targets, check=lambda: _lic_start(db, user.org_id))
        except StartError as e:
            raise _start_error(e) from e
        audit(db, user, "execution.retry", "execution", run_id, env=env.code, targets=todo)
        db.commit()
        return _run_view(store, run_id)

    @app.post("/api/v1/executions/{run_id}/pause", status_code=202)
    def pause(run_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        store, run, env = _controlled(db, user, run_id)
        if run["status"] not in ("QUEUED", "RUNNING"):
            raise err(409, "INVALID_STATE", f"cannot pause an execution that is {run['status']}")
        store.set_control(run_id, "PAUSE")  # observed by the worker at the next chunk boundary
        audit(db, user, "execution.pause", "execution", run_id, env=env.code)
        db.commit()
        return _run_view(store, run_id)

    @app.post("/api/v1/executions/{run_id}/resume", status_code=202)
    def resume(run_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        store, run, env = _controlled(db, user, run_id)
        if run["status"] != "PAUSED":
            raise err(409, "INVALID_STATE", f"cannot resume an execution that is {run['status']}")
        todo = [t for t, v in store.target_status(run_id).items() if v["status"] in ("PAUSED", "PENDING")]
        store.set_control(run_id, None)
        store.set_run_status(run_id, "QUEUED")
        audit(db, user, "execution.resume", "execution", run_id, env=env.code)
        db.commit()
        enqueue(run_id, todo)  # failed targets stay failed until explicitly retried
        return _run_view(store, run_id)

    @app.post("/api/v1/executions/{run_id}/cancel", status_code=202)
    def cancel(run_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        store, run, env = _controlled(db, user, run_id)
        if run["status"] in TERMINAL:
            raise err(409, "INVALID_STATE", f"execution is already {run['status']}")
        if run["status"] == "PAUSED":  # no worker holds it: finalize here; committed work is preserved
            store.mark_unfinished_targets(run_id, "CANCELLED")
            store.set_run_status(run_id, "CANCELLED")
            store.set_control(run_id, None)
        else:
            store.set_control(run_id, "CANCEL")
        audit(db, user, "execution.cancel", "execution", run_id, env=env.code)
        db.commit()
        return _run_view(store, run_id)

    # ------------------------------------------------------------------ schedules
    def _schedule_checked(core: ScheduleCore) -> None:
        try:
            validate_spec(core.kind, core.spec, core.timezone)
            validate_blackouts(core.blackouts)
        except ValueError as e:
            raise err(422, "INVALID_SCHEDULE", str(e)) from e

    def _naive_now() -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None)

    def _sched_view(db: Session, s: m.Schedule, env_code: str, flow_code: str, detail: bool = False) -> dict:
        last = db.scalars(select(m.ScheduleRun).where(m.ScheduleRun.schedule_id == s.id)
                          .order_by(m.ScheduleRun.fired_at.desc())).first()
        out = {"id": s.id, "name": s.name, "flow": flow_code, "environment": env_code, "kind": s.kind, "spec": s.spec,
               "timezone": s.timezone, "enabled": s.enabled, "version": s.pinned_version, "blackouts": s.blackouts,
               "retry": s.retry, "misfire_grace_seconds": s.misfire_grace_seconds, "next_run_at": s.next_run_at,
               "last_run_at": s.last_run_at,
               "last_outcome": last.outcome if last else None, "last_status": (last.final_status if last else None)}
        if detail:
            out["upcoming"] = _upcoming(s.kind, s.spec, s.timezone, s.blackouts, 5, s.anchor)
        return out

    def _upcoming(kind, spec, tz, blackouts, n, anchor=None) -> list[dict]:
        zone = tz_of(tz)
        return [{"at": t, "local": t.replace(tzinfo=timezone.utc).astimezone(zone).strftime("%a %Y-%m-%d %H:%M %Z"),
                 "blocked_by_blackout": in_blackout(blackouts, t, tz)}
                for t in next_n(kind, spec, tz, _naive_now(), n, anchor)]

    def _sched_load(db: Session, user: m.User, sid: str) -> tuple[m.Schedule, m.Environment, m.Flow]:
        sc = db.get(m.Schedule, sid)
        if not sc or sc.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "schedule not found")
        return sc, db.get(m.Environment, sc.environment_id), db.get(m.Flow, sc.flow_id)

    @app.post("/api/v1/schedules/preview")
    def schedule_preview(body: SchedulePreviewIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "schedule.manage")
        _schedule_checked(ScheduleCore(name="preview", **body.model_dump(exclude={"count"})))
        return {"times": _upcoming(body.kind, body.spec, body.timezone, body.blackouts, body.count, _naive_now())}

    @app.post("/api/v1/schedules", status_code=201)
    def create_schedule(body: ScheduleIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, body.environment)
        require(db, user, "schedule.manage", env)
        f = get_flow(db, user, body.flow)
        _schedule_checked(body)
        if body.version is not None:
            _latest(db, f, body.version)
        now = _naive_now()
        sc = m.Schedule(org_id=user.org_id, environment_id=env.id, flow_id=f.id, name=body.name, kind=body.kind,
                        spec=body.spec, timezone=body.timezone, enabled=body.enabled, pinned_version=body.version,
                        blackouts=body.blackouts, retry=body.retry.model_dump(),
                        misfire_grace_seconds=body.misfire_grace_seconds, anchor=now, created_by=user.id)
        sc.next_run_at = next_fire(body.kind, body.spec, body.timezone, now, now) if body.enabled else None
        db.add(sc)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", f"a schedule named '{body.name}' already exists in {env.code}")
        audit(db, user, "schedule.create", "schedule", sc.id, env=env.code, flow=f.code, name=sc.name)
        db.commit()
        return _sched_view(db, sc, env.code, f.code, True)

    @app.get("/api/v1/schedules")
    def list_schedules(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        out = []
        for sc in db.scalars(select(m.Schedule).where(m.Schedule.org_id == user.org_id).order_by(m.Schedule.name)):
            env = db.get(m.Environment, sc.environment_id)
            if allowed(db, user, "execution.read", env.id):
                out.append(_sched_view(db, sc, env.code, db.get(m.Flow, sc.flow_id).code))
        return {"items": out}

    @app.get("/api/v1/schedules/{sid}")
    def get_schedule(sid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        sc, env, f = _sched_load(db, user, sid)
        require(db, user, "execution.read", env)
        return _sched_view(db, sc, env.code, f.code, True)

    @app.put("/api/v1/schedules/{sid}")
    def update_schedule(sid: str, body: ScheduleCore, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        sc, env, f = _sched_load(db, user, sid)
        require(db, user, "schedule.manage", env)
        _schedule_checked(body)
        if body.version is not None:
            _latest(db, f, body.version)
        sc.name, sc.kind, sc.spec, sc.timezone = body.name, body.kind, body.spec, body.timezone
        sc.pinned_version, sc.blackouts, sc.retry = body.version, body.blackouts, body.retry.model_dump()
        sc.misfire_grace_seconds = body.misfire_grace_seconds
        sc.anchor = _naive_now()
        sc.next_run_at = next_fire(sc.kind, sc.spec, sc.timezone, sc.anchor, sc.anchor) if sc.enabled else None
        audit(db, user, "schedule.update", "schedule", sc.id, env=env.code, flow=f.code)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", "a schedule with that name already exists in this environment")
        return _sched_view(db, sc, env.code, f.code, True)

    def _toggle(sid: str, on: bool, user: m.User, db: Session) -> dict:
        sc, env, f = _sched_load(db, user, sid)
        require(db, user, "schedule.manage", env)
        sc.enabled = on
        now = _naive_now()
        # enabling never replays what was missed while disabled: the next fire is the next FUTURE time
        sc.next_run_at = next_fire(sc.kind, sc.spec, sc.timezone, now, sc.anchor) if on else None
        audit(db, user, "schedule.enable" if on else "schedule.disable", "schedule", sc.id, env=env.code)
        db.commit()
        return _sched_view(db, sc, env.code, f.code, True)

    @app.post("/api/v1/schedules/{sid}/enable")
    def enable_schedule(sid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        return _toggle(sid, True, user, db)

    @app.post("/api/v1/schedules/{sid}/disable")
    def disable_schedule(sid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        return _toggle(sid, False, user, db)

    @app.delete("/api/v1/schedules/{sid}", status_code=204)
    def delete_schedule(sid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        sc, env, f = _sched_load(db, user, sid)
        require(db, user, "schedule.manage", env)
        db.query(m.ScheduleRun).filter(m.ScheduleRun.schedule_id == sc.id).delete()
        db.delete(sc)
        audit(db, user, "schedule.delete", "schedule", sid, env=env.code, flow=f.code, name=sc.name)
        db.commit()

    @app.post("/api/v1/schedules/{sid}/run-now", status_code=202)
    def run_schedule_now(sid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        sc, env, f = _sched_load(db, user, sid)
        require(db, user, "flow.execute", env)  # running is an execute action, not a schedule-edit action
        hist = m.ScheduleRun(schedule_id=sc.id, scheduled_for=_naive_now(), origin="MANUAL", outcome="CLAIMED")
        db.add(hist)
        db.commit()
        try:
            run_id = start_execution(db, store=exec_store(), secrets=settings.secrets, enqueue=enqueue, org_id=user.org_id,
                                     flow=f, env=env, version=sc.pinned_version, actor_id=user.id, source="schedule-manual", licence=settings.licence,
                                     source_ref=sc.id)
        except StartError as e:
            hist.outcome = {"ALREADY_RUNNING": "SKIPPED_OVERLAP", "NOT_DEPLOYED": "SKIPPED_NOT_DEPLOYED"}.get(e.code, "ERROR")
            hist.detail, hist.settled = e.message, True
            db.commit()
            raise _start_error(e) from e
        hist.outcome, hist.run_id = "TRIGGERED", run_id
        db.commit()
        return {"id": run_id, "status": exec_store().run_info(run_id)["status"]}

    @app.get("/api/v1/schedules/{sid}/history")
    def schedule_history(sid: str, limit: int = 50, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        sc, env, f = _sched_load(db, user, sid)
        require(db, user, "execution.read", env)
        rows = db.scalars(select(m.ScheduleRun).where(m.ScheduleRun.schedule_id == sc.id)
                          .order_by(m.ScheduleRun.fired_at.desc()).limit(min(max(limit, 1), 200))).all()
        return {"items": [{"scheduled_for": r.scheduled_for, "fired_at": r.fired_at, "origin": r.origin, "outcome": r.outcome,
                           "detail": r.detail, "run_id": r.run_id, "retries_used": r.retries_used,
                           "final_status": r.final_status} for r in rows]}

    # ------------------------------------------------------------------ API triggers
    def _hash_token(tok: str) -> str:
        return hashlib.sha256(tok.encode()).hexdigest()  # tokens are 256-bit random, so a plain hash is sufficient

    def _new_token(trigger_id: str) -> str:
        return f"udi_trg_{trigger_id}_{pysecrets.token_urlsafe(32)}"

    def _trigger_view(t: m.Trigger, env_code: str, flow_code: str) -> dict:
        return {"id": t.id, "name": t.name, "flow": flow_code, "environment": env_code, "enabled": t.enabled,
                "version": t.pinned_version, "last_fired_at": t.last_fired_at, "url_path": f"/api/v1/hooks/{t.id}"}

    @app.post("/api/v1/triggers", status_code=201)
    def create_trigger(body: TriggerIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, body.environment)
        require(db, user, "schedule.manage", env)
        f = get_flow(db, user, body.flow)
        if body.version is not None:
            _latest(db, f, body.version)
        t = m.Trigger(org_id=user.org_id, environment_id=env.id, flow_id=f.id, name=body.name, token_hash="",
                      pinned_version=body.version, created_by=user.id)
        db.add(t)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", "a trigger with that name already exists in this environment")
        token = _new_token(t.id)
        t.token_hash = _hash_token(token)
        audit(db, user, "trigger.create", "trigger", t.id, env=env.code, flow=f.code)
        db.commit()
        return {**_trigger_view(t, env.code, f.code), "token": token,
                "note": "Store this token now. It is shown only once and cannot be retrieved later."}

    @app.get("/api/v1/triggers")
    def list_triggers(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        out = []
        for t in db.scalars(select(m.Trigger).where(m.Trigger.org_id == user.org_id).order_by(m.Trigger.name)):
            env = db.get(m.Environment, t.environment_id)
            if allowed(db, user, "schedule.manage", env.id):
                out.append(_trigger_view(t, env.code, db.get(m.Flow, t.flow_id).code))
        return {"items": out}

    def _trigger_load(db, user, tid):
        t = db.get(m.Trigger, tid)
        if not t or t.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "trigger not found")
        env = db.get(m.Environment, t.environment_id)
        require(db, user, "schedule.manage", env)
        return t, env, db.get(m.Flow, t.flow_id)

    @app.post("/api/v1/triggers/{tid}/rotate-token")
    def rotate_trigger(tid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        t, env, f = _trigger_load(db, user, tid)
        token = _new_token(t.id)
        t.token_hash = _hash_token(token)  # the old token stops working immediately
        audit(db, user, "trigger.rotate", "trigger", t.id, env=env.code)
        db.commit()
        return {**_trigger_view(t, env.code, f.code), "token": token}

    @app.post("/api/v1/triggers/{tid}/{action}")
    def toggle_trigger(tid: str, action: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        if action not in ("enable", "disable"):
            raise err(404, "NOT_FOUND", "unknown action")
        t, env, f = _trigger_load(db, user, tid)
        t.enabled = action == "enable"
        audit(db, user, f"trigger.{action}", "trigger", t.id, env=env.code)
        db.commit()
        return _trigger_view(t, env.code, f.code)

    @app.delete("/api/v1/triggers/{tid}", status_code=204)
    def delete_trigger(tid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        t, env, f = _trigger_load(db, user, tid)
        db.delete(t)
        audit(db, user, "trigger.delete", "trigger", tid, env=env.code, flow=f.code)
        db.commit()

    hook_hits: dict[str, deque] = defaultdict(deque)

    @app.post("/api/v1/hooks/{tid}", status_code=202)
    def fire_trigger(tid: str, cred: HTTPAuthorizationCredentials | None = Depends(bearer), db: Session = Depends(get_db)):
        """Called by external systems. Authenticated by the trigger's own bearer token, not a user session."""
        t = db.get(m.Trigger, tid)
        ok = bool(t and cred and hmac.compare_digest(_hash_token(cred.credentials), t.token_hash))
        if not ok:  # identical answer for unknown id and wrong token: no enumeration
            raise err(401, "UNAUTHENTICATED", "invalid trigger credentials")
        q, now = hook_hits[tid], time.time()
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= settings.trigger_calls_per_minute:
            raise err(429, "RATE_LIMITED", "too many trigger calls")
        q.append(now)
        if not t.enabled:
            raise err(403, "TRIGGER_DISABLED", "this trigger is disabled")
        env, f = db.get(m.Environment, t.environment_id), db.get(m.Flow, t.flow_id)
        try:
            run_id = start_execution(db, store=exec_store(), secrets=settings.secrets, enqueue=enqueue, org_id=t.org_id,
                                     flow=f, env=env, version=t.pinned_version, source="trigger", source_ref=t.id, licence=settings.licence)
        except StartError as e:
            raise _start_error(e) from e
        t.last_fired_at = _naive_now()
        db.commit()
        return {"id": run_id, "status": exec_store().run_info(run_id)["status"]}

    # ------------------------------------------------------------------ notifications
    dispatcher = Dispatcher(store_engine, settings.secrets, allow_private=settings.allow_private_destinations,
                            allow_http=settings.allow_http_destinations, base_url=settings.public_url)
    test_hits: dict[str, deque] = defaultdict(deque)
    SETTINGS_KEYS = {"email": {"host", "port", "security", "username", "from", "to"}, "teams": set(), "webhook": set()}
    SECRET_KEYS = {"email": {"password"}, "teams": {"url"}, "webhook": {"url", "signing_secret"}}

    def _validate_channel(db: Session, user: m.User, body: ChannelIn, existing_secrets: dict | None = None) -> dict:
        """Returns the cleaned settings. Raises 422 with a precise message."""
        if body.kind not in KINDS:
            raise err(422, "INVALID_CHANNEL", f"kind must be one of {list(KINDS)}")
        bad = [e for e in body.events if e not in EVENTS]
        if bad:
            raise err(422, "INVALID_CHANNEL", f"unknown event(s) {bad}")
        envs = {e.code for e in db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id))}
        if set(body.environments) - envs:
            raise err(422, "INVALID_CHANNEL", f"unknown environment(s) {sorted(set(body.environments) - envs)}")
        flows_ = {f.code for f in db.scalars(select(m.Flow).where(m.Flow.org_id == user.org_id))}
        if set(body.flows) - flows_:
            raise err(422, "INVALID_CHANNEL", f"unknown integration(s) {sorted(set(body.flows) - flows_)}")
        extra = set(body.secrets) - SECRET_KEYS[body.kind]
        if extra:
            raise err(422, "INVALID_CHANNEL", f"unexpected secret field(s) {sorted(extra)} for a {body.kind} channel")
        clean = {k: v for k, v in body.settings.items() if k in SETTINGS_KEYS[body.kind]}
        merged = {**(existing_secrets or {}), **body.secrets}
        try:
            if body.kind == "email":
                host, port = str(clean.get("host", "")).strip(), int(clean.get("port", 587))
                if not 1 <= port <= 65535 or clean.get("security", "starttls") not in ("starttls", "ssl", "none"):
                    raise UnsafeDestination("port must be 1-65535 and security one of starttls, ssl, none")
                check_host(host, port, settings.allow_private_destinations)
                check_recipients([str(clean.get("from", ""))], 1)
                clean["to"] = check_recipients([str(x) for x in clean.get("to", [])])
                clean.update(host=host, port=port, security=clean.get("security", "starttls"))
            else:
                if not merged.get("url"):
                    raise UnsafeDestination("a destination URL is required")
                check_url(merged["url"], settings.allow_private_destinations, settings.allow_http_destinations)
        except UnsafeDestination as e:
            raise err(422, "UNSAFE_DESTINATION" if "private" in str(e) or "https" in str(e) else "INVALID_CHANNEL", str(e)) from e
        except (ValueError, TypeError) as e:
            raise err(422, "INVALID_CHANNEL", f"invalid settings: {e}") from e
        return clean

    def _channel_view(c: m.NotificationConfig) -> dict:
        hint = c.settings.get("host") if c.kind == "email" else ("(secret)" if c.secret_ref else "")
        if c.kind != "email" and c.secret_ref:
            try:
                from urllib.parse import urlsplit
                hint = urlsplit(settings.secrets.get(c.secret_ref).get("url", "")).hostname or "(secret)"
            except Exception:  # noqa: BLE001
                hint = "(secret)"
        return {"id": c.id, "name": c.name, "kind": c.kind, "settings": c.settings, "destination": hint,
                "has_secret": bool(c.secret_ref), "events": c.events, "environments": c.environments, "flows": c.flows,
                "throttle_seconds": c.throttle_seconds, "enabled": c.enabled}

    def _chan_load(db: Session, user: m.User, cid: str) -> m.NotificationConfig:
        c = db.get(m.NotificationConfig, cid)
        if not c or c.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "channel not found")
        return c

    @app.get("/api/v1/notifications/events")
    def notification_events(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "notification.manage")
        return {"items": [{"event": k, **v} for k, v in EVENTS.items()]}

    @app.post("/api/v1/notifications/channels", status_code=201)
    def create_channel(body: ChannelIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "notification.manage")
        clean = _validate_channel(db, user, body)
        # Secrets are written FIRST, through their own connection, before this request's session takes the database
        # write lock (an explicit flush would otherwise deadlock a single-writer database like SQLite). The id is
        # generated up front so the reference is known; the orphan secret is removed if the insert is refused.
        cid = str(uuid.uuid4())
        ref = f"notif/{user.org_id}/{cid}" if body.secrets else None
        if ref:
            settings.secrets.put(ref, body.secrets)
        c = m.NotificationConfig(id=cid, org_id=user.org_id, name=body.name, kind=body.kind, settings=clean, secret_ref=ref,
                                 events=sorted(set(body.events)), environments=body.environments, flows=body.flows,
                                 throttle_seconds=body.throttle_seconds, enabled=body.enabled, created_by=user.id)
        db.add(c)
        audit(db, user, "notification.channel_create", "channel", cid, name=c.name, kind=c.kind, secret_keys=sorted(body.secrets))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            if ref:
                settings.secrets.delete(ref)
            raise err(409, "CONFLICT", f"a channel named '{body.name}' already exists")
        return _channel_view(c)

    @app.get("/api/v1/notifications/channels")
    def list_channels(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "notification.manage")
        rows = db.scalars(select(m.NotificationConfig).where(m.NotificationConfig.org_id == user.org_id)
                          .order_by(m.NotificationConfig.name)).all()
        return {"items": [_channel_view(c) for c in rows]}

    @app.put("/api/v1/notifications/channels/{cid}")
    def update_channel(cid: str, body: ChannelIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "notification.manage")
        c = _chan_load(db, user, cid)
        if body.kind != c.kind:
            raise err(422, "INVALID_CHANNEL", "the channel type cannot be changed; create a new channel")
        old = settings.secrets.get(c.secret_ref) if c.secret_ref else {}
        clean = _validate_channel(db, user, body, old)
        ref = c.secret_ref
        if body.secrets:  # only provided secrets are replaced; omitted ones are kept (written before the ORM changes)
            ref = ref or f"notif/{user.org_id}/{c.id}"
            settings.secrets.put(ref, {**old, **body.secrets})
        c.secret_ref = ref
        c.name, c.settings, c.events = body.name, clean, sorted(set(body.events))
        c.environments, c.flows, c.throttle_seconds, c.enabled = body.environments, body.flows, body.throttle_seconds, body.enabled
        audit(db, user, "notification.channel_update", "channel", c.id, name=c.name, secret_keys_changed=sorted(body.secrets))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise err(409, "CONFLICT", f"a channel named '{body.name}' already exists")
        return _channel_view(c)

    @app.post("/api/v1/notifications/channels/{cid}/{action}")
    def channel_action(cid: str, action: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "notification.manage")
        c = _chan_load(db, user, cid)
        if action in ("enable", "disable"):
            c.enabled = action == "enable"
            audit(db, user, f"notification.channel_{action}", "channel", c.id)
            db.commit()
            return _channel_view(c)
        if action == "test":
            q, now = test_hits[user.id], time.time()
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= 5:
                raise err(429, "RATE_LIMITED", "too many test sends; wait a minute")
            q.append(now)
            res = dispatcher.send_test(c, user.email)
            audit(db, user, "notification.channel_test", "channel", c.id, ok=res.ok)
            db.commit()
            return {"ok": res.ok, "error": res.error}
        raise err(404, "NOT_FOUND", "unknown action")

    @app.delete("/api/v1/notifications/channels/{cid}", status_code=204)
    def delete_channel(cid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "notification.manage")
        c = _chan_load(db, user, cid)
        db.query(m.NotificationHistory).filter(m.NotificationHistory.config_id == c.id).delete()
        audit(db, user, "notification.channel_delete", "channel", c.id, name=c.name)
        db.delete(c)
        db.commit()

    @app.get("/api/v1/notifications/history")
    def notification_history(channel: Optional[str] = None, status: Optional[str] = None, event: Optional[str] = None,
                             limit: int = 100, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "notification.manage")
        q = select(m.NotificationHistory, m.NotificationConfig.name).join(
            m.NotificationConfig, m.NotificationConfig.id == m.NotificationHistory.config_id
        ).where(m.NotificationHistory.org_id == user.org_id)
        if channel:
            q = q.where(m.NotificationHistory.config_id == channel)
        if status:
            q = q.where(m.NotificationHistory.status == status)
        if event:
            q = q.where(m.NotificationHistory.event == event)
        rows = db.execute(q.order_by(m.NotificationHistory.created_at.desc()).limit(min(max(limit, 1), 500))).all()
        return {"items": [{"id": h.id, "channel": name, "channel_id": h.config_id, "event": h.event, "status": h.status,
                           "attempts": h.attempts, "last_error": h.last_error, "created_at": h.created_at, "sent_at": h.sent_at,
                           "next_attempt_at": h.next_attempt_at, "title": (h.payload or {}).get("title", "")} for h, name in rows]}

    @app.post("/api/v1/notifications/history/{hid}/retry", status_code=202)
    def retry_notification(hid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "notification.manage")
        h = db.get(m.NotificationHistory, hid)
        if not h or h.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "notification not found")
        if h.status not in ("ABANDONED", "FAILED"):
            raise err(409, "INVALID_STATE", f"only abandoned notifications can be retried (this one is {h.status})")
        h.status, h.attempts, h.next_attempt_at, h.last_error = "PENDING", 0, datetime.now(timezone.utc).replace(tzinfo=None), ""
        audit(db, user, "notification.retry", "notification", h.id)
        db.commit()
        return {"id": h.id, "status": h.status}

    # ------------------------------------------------------------------ Oracle Fusion: templates + job results
    @app.post("/api/v1/fusion/templates", status_code=201)
    def create_fusion_template(body: TemplateIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.design")
        try:
            out = fusion_templates.create_version(user.org_id, body.definition)  # next immutable version
        except TemplateError as e:
            raise HTTPException(422, detail={"code": "INVALID_TEMPLATE", "message": str(e), "problems": e.problems})
        audit(db, user, "fusion.template_create", "template", f"{out['kind']}/{out['code']}", version=out["version"])
        db.commit()
        return out

    @app.get("/api/v1/fusion/templates")
    def list_fusion_templates(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        return {"items": fusion_templates.list_templates(user.org_id)}

    @app.get("/api/v1/fusion/templates/{kind}/{code}/{version}")
    def get_fusion_template(kind: str, code: str, version: int, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "flow.read")
        if kind not in ("fbdi", "hdl"):
            raise err(404, "NOT_FOUND", "template not found")
        try:
            return fusion_templates.get_template(user.org_id, kind, code, version)
        except (TemplateError, ArtifactError, ValueError):
            raise err(404, "NOT_FOUND", "template not found")

    def _run_for_artifacts(db, user, run_id: str, perm: str):
        store = exec_store()
        run = store.run_info(run_id)
        env = run_env(db, user, run)
        require(db, user, perm, env)
        return env, run

    @app.get("/api/v1/executions/{run_id}/fusion")
    def execution_fusion(run_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Per-target Fusion job summary. Error lines may contain business data, so they need execution.view_payload."""
        env, _ = _run_for_artifacts(db, user, run_id, "execution.read")
        detail = allowed(db, user, "execution.view_payload", env.id)
        art = get_store()
        out: dict[str, dict] = {}
        base = f"runs/{clean_path(run_id)}"
        targets = sorted({a.path.split("/")[2] for a in art.list(base) if len(a.path.split("/")) > 3})
        for t in targets:
            try:
                state = json.loads(art.get(f"{base}/{t}/fusion-state.json")) if art.exists(f"{base}/{t}/fusion-state.json") else None
                res = json.loads(art.get(f"{base}/{t}/fusion-result.json")) if art.exists(f"{base}/{t}/fusion-result.json") else None
            except (ArtifactError, ValueError):
                continue
            if not state and not res:
                continue
            row = {"phase": (state or {}).get("phase"), "job_id": (state or {}).get("job_id") or (res or {}).get("job_id")}
            if res:
                row.update({k: res.get(k) for k in ("kind", "outcome", "status", "content_id", "file_name", "rows", "files", "polls", "error_count", "catalog",
                                                    "submitted_at", "completed_at", "reason", "warning_policy")})
                row["errors"] = res.get("errors", []) if detail else []
                row["errors_hidden"] = bool(res.get("error_count")) and not detail
            out[t] = row
        return {"targets": out}

    @app.get("/api/v1/executions/{run_id}/artifacts")
    def list_artifacts(run_id: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        _run_for_artifacts(db, user, run_id, "execution.read")
        base = f"runs/{clean_path(run_id)}"
        return {"items": [{"name": a.path[len(base) + 1:], "size": a.size, "modified": a.modified}
                          for a in get_store().list(base) if "/spool/" not in a.path]}

    @app.get("/api/v1/executions/{run_id}/artifacts/{name:path}")
    def download_artifact(run_id: str, name: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env, _ = _run_for_artifacts(db, user, run_id, "execution.view_payload")  # artifacts can hold business data
        try:
            path = clean_path(f"runs/{clean_path(run_id)}/{name}")
            data = get_store().get(path)
        except ArtifactError:
            raise err(404, "NOT_FOUND", "artifact not found")
        audit(db, user, "execution.artifact_download", "execution", run_id, env=env.code, artifact=name, bytes=len(data))
        db.commit()
        fname = name.rsplit("/", 1)[-1]
        return Response(content=data, media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"', "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    # ------------------------------------------------------------------ Secure Agents
    if settings.agent_signing_key:
        gateway = AgentGateway(store_engine, settings.agent_signing_key, min_version=settings.agent_min_version)
        set_gateway(gateway)
    agent_hits: dict[str, deque] = defaultdict(deque)

    def _agent_unavailable():
        if not settings.agent_signing_key:
            raise err(503, "AGENT_UNAVAILABLE", "Secure Agent support is not configured on this server")

    def _auth_agent(db: Session, headers, method: str, path: str, body: bytes) -> m.SecureAgent:
        """Verify an agent's signed request. Every failure looks the same (no oracle) except a VALID request from a revoked agent."""
        generic = err(401, "UNAUTHENTICATED", "invalid agent credentials")
        h = {k.lower(): v for k, v in headers.items()}
        a = db.get(m.SecureAgent, h.get("x-udi-agent", "")) if h.get("x-udi-agent") else None
        if not a or len(body) > 40_000_000:
            raise generic
        now = _naive_now()
        keys = [a.public_key] + ([a.prev_public_key] if a.prev_public_key and a.prev_valid_until and a.prev_valid_until > now else [])
        if not any(AP.check_request_signature(k, h, method, path, body) for k in keys) or not AP.timestamp_ok(h.get("x-udi-timestamp", "")):
            raise generic
        if a.status != "ACTIVE":
            raise err(403, "AGENT_REVOKED", "this agent has been revoked")
        db.query(m.AgentNonce).filter(m.AgentNonce.expires_at < now).delete()
        db.add(m.AgentNonce(agent_id=a.id, nonce=h["x-udi-nonce"][:64], expires_at=now + timedelta(seconds=AP.NONCE_TTL_SECONDS)))
        try:
            db.commit()
        except IntegrityError:  # the same (agent, nonce) twice: a replay
            db.rollback()
            raise generic
        return a

    async def _agent_request(request: Request) -> tuple[m.SecureAgent, dict]:
        from fastapi.concurrency import run_in_threadpool
        _agent_unavailable()
        body = await request.body()

        def work():
            with SessionLocal() as db:
                a = _auth_agent(db, request.headers, request.method, request.url.path, body)
                db.expunge(a)
                return a
        a = await run_in_threadpool(work)
        try:
            return a, (json.loads(body) if body else {})
        except ValueError:
            raise err(400, "BAD_REQUEST", "body must be JSON")

    @app.post("/api/v1/agent/enroll")
    async def agent_enroll(request: Request):
        from fastapi.concurrency import run_in_threadpool
        _agent_unavailable()
        ip = request.client.host if request.client else ""
        q, now = agent_hits[ip], time.time()
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= 10:
            raise err(429, "RATE_LIMITED", "too many enrolment attempts")
        q.append(now)
        try:
            d = json.loads(await request.body())
            token, name, pub, proof = str(d["token"]), str(d["name"]), str(d["public_key"]), str(d["proof"])
        except (ValueError, KeyError, TypeError):
            raise err(400, "BAD_REQUEST", "token, name, public_key and proof are required")

        def work():
            with SessionLocal() as db:
                bad = err(400, "ENROLMENT_REFUSED", "the enrolment token is invalid, expired or already used")
                en = db.scalar(select(m.AgentEnrollment).where(m.AgentEnrollment.token_hash == hashlib.sha256(token.encode()).hexdigest()))
                if not en or en.used_at or en.expires_at < _naive_now():
                    raise bad
                try:
                    if len(AP.unb64(pub)) != 32:
                        raise ValueError
                except ValueError:
                    raise err(400, "BAD_REQUEST", "public_key must be a base64 Ed25519 public key")
                if name != en.name or not AP.verify(pub, proof, f"udi-enroll:{token}:{name}:{pub}".encode()):
                    raise err(400, "ENROLMENT_REFUSED", "proof of key possession failed")  # the agent must hold the private key
                claimed = db.execute(update(m.AgentEnrollment).where(m.AgentEnrollment.id == en.id, m.AgentEnrollment.used_at.is_(None))
                                     .values(used_at=_naive_now())).rowcount
                if claimed != 1:
                    raise bad  # lost a race: the token is single-use
                a = m.SecureAgent(org_id=en.org_id, name=en.name, status="ACTIVE", public_key=pub, version=str(d.get("version", ""))[:32],
                                  hostname=str(d.get("hostname", ""))[:200], platform=str(d.get("platform", ""))[:100], created_by=en.created_by)
                db.add(a)
                db.flush()
                db.add(m.AuditEvent(org_id=en.org_id, actor_id=None, action="agent.enrolled", entity_type="agent", entity_id=a.id,
                                    detail={"name": a.name, "fingerprint": AP.fingerprint(pub), "hostname": a.hostname}))
                db.commit()
                return {"agent_id": a.id, "server_public_key": gateway.public_key, "poll_seconds": 20}
        return await run_in_threadpool(work)

    @app.post("/api/v1/agent/heartbeat")
    async def agent_heartbeat(request: Request):
        from fastapi.concurrency import run_in_threadpool
        a, d = await _agent_request(request)

        def work():
            with SessionLocal() as db:
                ag = db.get(m.SecureAgent, a.id)
                ag.last_heartbeat = _naive_now()
                ag.version, ag.hostname, ag.platform = str(d.get("version", ""))[:32], str(d.get("hostname", ""))[:200], str(d.get("platform", ""))[:100]
                ag.info = {k: d.get(k) for k in ("active_rpcs", "sessions", "uptime_s", "allowed_types", "policy_digest", "allowed_hosts_count", "allowed_dirs_count",
                                                 "allow_execution", "active_runs", "run_capacity", "reports_error_messages")
                           if isinstance(d.get(k), (int, str, list))}
                age = (_naive_now() - (ag.key_rotated_at or ag.created_at)).days
                db.commit()
                return {"status": "ACTIVE", "latest_version": AGENT_VERSION, "min_version": settings.agent_min_version,
                        "upgrade_required": version_tuple(ag.version) < version_tuple(settings.agent_min_version),
                        "rotate_recommended": age >= settings.agent_key_max_age_days, "server_time": int(time.time())}
        return await run_in_threadpool(work)

    @app.post("/api/v1/agent/poll")
    async def agent_poll(request: Request):
        import asyncio
        from fastapi.concurrency import run_in_threadpool
        a, d = await _agent_request(request)
        deadline = time.monotonic() + min(max(float(d.get("wait_seconds", 20)), 0), 25)

        def claim():
            with SessionLocal() as db:
                now = _naive_now()
                row = db.scalars(select(m.AgentRpc).where(m.AgentRpc.agent_id == a.id, m.AgentRpc.status == "PENDING", m.AgentRpc.expires_at > now)
                                 .order_by(m.AgentRpc.created_at).limit(1)).first()
                if not row:
                    return None
                n = db.execute(update(m.AgentRpc).where(m.AgentRpc.id == row.id, m.AgentRpc.status == "PENDING")
                               .values(status="DELIVERED", delivered_at=now)).rowcount
                db.commit()
                return {"id": row.id, "payload": row.payload} if n == 1 else None
        while True:
            rpc = await run_in_threadpool(claim)
            if rpc or time.monotonic() >= deadline:
                return {"rpc": rpc}
            await asyncio.sleep(0.2)

    @app.post("/api/v1/agent/result")
    async def agent_result(request: Request):
        from fastapi.concurrency import run_in_threadpool
        a, d = await _agent_request(request)

        def work():
            with SessionLocal() as db:
                row = db.get(m.AgentRpc, str(d.get("rpc_id", "")))
                if not row or row.agent_id != a.id:
                    raise err(404, "NOT_FOUND", "unknown instruction")
                res = d.get("result") or {}
                ok = bool(res.get("ok"))
                text = json.dumps(res, separators=(",", ":"), default=str)
                n = db.execute(update(m.AgentRpc).where(m.AgentRpc.id == row.id, m.AgentRpc.status == "DELIVERED").values(
                    status="DONE" if ok else "FAILED", result=text, completed_at=_naive_now(), bytes_in=len(text),
                    error_code=None if ok else str((res.get("error") or {}).get("code", "AGENT_ERROR"))[:48])).rowcount
                db.commit()
                return {"accepted": n == 1}  # a result for an expired/cancelled instruction is ignored
        return await run_in_threadpool(work)

    @app.post("/api/v1/agent/run-report")
    async def agent_run_report(request: Request):
        """Signed progress report from an agent that is running an execution ENTIRELY on its side. Carries statuses, counters and error
        codes with counts: never a record, a record key or a message taken from the data. The reply carries any pause/cancel request."""
        from fastapi.concurrency import run_in_threadpool
        a, d = await _agent_request(request)
        run_id = str(d.get("run_id", ""))

        def work():
            store = exec_store()
            run = store.run_info(run_id)
            if not run or run.get("org_id") != a.org_id or run.get("agent_id") != a.id:
                raise err(404, "NOT_FOUND", "unknown run")
            try:
                return agent_exec.apply_report(store, run, d)
            except agent_exec.AgentExecError as e:
                raise err(422, e.code, e.message)
        res = await run_in_threadpool(work)
        if res.get("started"):
            notify_execution_started(store_engine, exec_store(), run_id, settings.public_url)
        if res.get("finished"):
            notify_execution_finished(store_engine, exec_store(), run_id, settings.public_url)
        return {"accepted": res["accepted"], "control": res.get("control")}

    @app.get("/api/v1/environments/{code}/agent-execution")
    def get_agent_execution(code: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, code)
        require_any(db, user, "flow.read")
        aid = agent_exec.agent_for(env)
        ag = db.get(m.SecureAgent, aid) if aid else None
        return {"environment": env.code, "enabled": bool(ag), "agent": {"id": ag.id, "name": ag.name, "online": bool(ag.last_heartbeat and (_naive_now() - ag.last_heartbeat).total_seconds() <= 60),
                                                                          "allows_execution": bool((ag.info or {}).get("allow_execution"))} if ag else None,
                "can_manage": allowed(db, user, "env.manage", env.id)}

    @app.put("/api/v1/environments/{code}/agent-execution")
    def set_agent_execution(code: str, body: AgentExecIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Run this environment's executions entirely on a Secure Agent. Needs the administrator's choice AND the agent's own local consent."""
        env = env_by_code(db, user, code)
        require(db, user, "env.manage", env)
        ag = db.get(m.SecureAgent, body.agent_id)
        if not ag or ag.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "agent not found")
        if ag.status != "ACTIVE":
            raise err(409, "AGENT_REVOKED", "that Secure Agent has been revoked")
        if not (ag.info or {}).get("allow_execution"):
            raise err(409, "AGENT_NOT_ENABLED", "that agent has not enabled whole executions in its own configuration (agent.json: \"allow_execution\": true), or has not reported yet")
        try:
            agent_exec.ensure_capable(ag)
        except agent_exec.AgentExecError as e:
            raise err(409, e.code, e.message)
        env.execution_policy = {**(env.execution_policy or {}), "agent_execution": {"agent_id": ag.id}}
        audit(db, user, "env.agent_execution_set", "environment", env.code, env=env.code, agent=ag.name)
        db.commit()
        return get_agent_execution(code, user, db)

    @app.delete("/api/v1/environments/{code}/agent-execution")
    def clear_agent_execution(code: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, code)
        require(db, user, "env.manage", env)
        pol = dict(env.execution_policy or {})
        if "agent_execution" not in pol:
            raise err(404, "NOT_FOUND", "this environment does not run executions on an agent")
        pol.pop("agent_execution")
        env.execution_policy = pol
        audit(db, user, "env.agent_execution_cleared", "environment", env.code, env=env.code)
        db.commit()
        return get_agent_execution(code, user, db)

    @app.post("/api/v1/agent/rotate")
    async def agent_rotate(request: Request):
        from fastapi.concurrency import run_in_threadpool
        a, d = await _agent_request(request)
        pub = str(d.get("new_public_key", ""))
        try:
            if len(AP.unb64(pub)) != 32:
                raise ValueError
        except ValueError:
            raise err(400, "BAD_REQUEST", "new_public_key must be a base64 Ed25519 public key")

        def work():
            with SessionLocal() as db:
                ag = db.get(m.SecureAgent, a.id)
                if pub in (ag.public_key, ag.prev_public_key):
                    raise err(400, "BAD_REQUEST", "that key is already in use; generate a new one")
                ag.prev_public_key, ag.prev_valid_until = ag.public_key, _naive_now() + timedelta(seconds=settings.agent_key_grace_seconds)
                ag.public_key, ag.key_rotated_at = pub, _naive_now()
                db.add(m.AuditEvent(org_id=ag.org_id, actor_id=None, action="agent.key_rotated", entity_type="agent", entity_id=ag.id,
                                    detail={"fingerprint": AP.fingerprint(pub)}))
                db.commit()
                return {"ok": True, "old_key_valid_for_seconds": settings.agent_key_grace_seconds}
        return await run_in_threadpool(work)

    # ---- admin
    def _agent_view(a: m.SecureAgent) -> dict:
        now = _naive_now()
        return {"id": a.id, "name": a.name, "status": a.status, "version": a.version, "hostname": a.hostname, "platform": a.platform,
                "last_heartbeat": a.last_heartbeat, "online": bool(a.status == "ACTIVE" and a.last_heartbeat and (now - a.last_heartbeat).total_seconds() <= 60),
                "outdated": bool(a.version) and version_tuple(a.version) < version_tuple(settings.agent_min_version),
                "fingerprint": AP.fingerprint(a.public_key), "created_at": a.created_at, "revoked_at": a.revoked_at,
                "key_rotated_at": a.key_rotated_at, "info": a.info or {}}

    @app.post("/api/v1/agents/enrollments", status_code=201)
    def create_enrollment(body: EnrollmentIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        _agent_unavailable()
        require(db, user, "agent.manage")
        if db.scalar(select(m.SecureAgent.id).where(m.SecureAgent.org_id == user.org_id, m.SecureAgent.name == body.name)):
            raise err(409, "CONFLICT", f"an agent named '{body.name}' already exists")
        token = "udi_enr_" + pysecrets.token_urlsafe(32)
        en = m.AgentEnrollment(org_id=user.org_id, name=body.name, token_hash=hashlib.sha256(token.encode()).hexdigest(),
                               expires_at=_naive_now() + timedelta(minutes=body.ttl_minutes), created_by=user.id)
        db.add(en)
        audit(db, user, "agent.enrollment_create", "agent", en.id, name=body.name, ttl_minutes=body.ttl_minutes)
        db.commit()
        return {"id": en.id, "name": en.name, "token": token, "expires_at": en.expires_at, "server_public_key": gateway.public_key,
                "note": "This token is shown only once and works once. Run: python -m udi.agent enroll --url <this server> --token <token> --name " + en.name}

    @app.get("/api/v1/agents")
    def list_agents(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "agent.manage")
        agents = db.scalars(select(m.SecureAgent).where(m.SecureAgent.org_id == user.org_id).order_by(m.SecureAgent.name)).all()
        pend = db.scalars(select(m.AgentEnrollment).where(m.AgentEnrollment.org_id == user.org_id, m.AgentEnrollment.used_at.is_(None),
                                                          m.AgentEnrollment.expires_at > _naive_now())).all()
        return {"items": [_agent_view(a) for a in agents],
                "pending": [{"id": e.id, "name": e.name, "expires_at": e.expires_at} for e in pend]}

    @app.get("/api/v1/agents/available")
    def available_agents(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "connection.manage")
        now = _naive_now()
        rows = db.scalars(select(m.SecureAgent).where(m.SecureAgent.org_id == user.org_id, m.SecureAgent.status == "ACTIVE").order_by(m.SecureAgent.name)).all()
        return {"items": [{"id": a.id, "name": a.name, "online": bool(a.last_heartbeat and (now - a.last_heartbeat).total_seconds() <= 60)} for a in rows]}

    def _agent_load(db, user, aid):
        a = db.get(m.SecureAgent, aid)
        if not a or a.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "agent not found")
        return a

    @app.post("/api/v1/agents/{aid}/revoke")
    def revoke_agent(aid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "agent.manage")
        a = _agent_load(db, user, aid)
        if a.status == "REVOKED":
            raise err(409, "INVALID_STATE", "already revoked")
        a.status, a.revoked_at = "REVOKED", _naive_now()
        n = db.execute(update(m.AgentRpc).where(m.AgentRpc.agent_id == a.id, m.AgentRpc.status.in_(("PENDING", "DELIVERED")))
                       .values(status="FAILED", error_code="AGENT_REVOKED", completed_at=_naive_now())).rowcount
        audit(db, user, "agent.revoke", "agent", a.id, name=a.name, cancelled_instructions=n)
        db.commit()
        return _agent_view(a)

    @app.delete("/api/v1/agents/enrollments/{eid}", status_code=204)
    def cancel_enrollment(eid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "agent.manage")
        e = db.get(m.AgentEnrollment, eid)
        if not e or e.org_id != user.org_id:
            raise err(404, "NOT_FOUND", "enrolment not found")
        db.delete(e)
        audit(db, user, "agent.enrollment_cancel", "agent", eid)
        db.commit()

    @app.get("/api/v1/agents/{aid}/activity")
    def agent_activity(aid: str, limit: int = 50, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "agent.manage")
        a = _agent_load(db, user, aid)
        rows = db.scalars(select(m.AgentRpc).where(m.AgentRpc.agent_id == a.id).order_by(m.AgentRpc.created_at.desc()).limit(min(max(limit, 1), 200))).all()
        return {"items": [{"op": r.op, "connector_type": r.connector_type, "destination": r.destination, "status": r.status, "error_code": r.error_code,
                           "created_at": r.created_at, "ms": int((r.completed_at - r.created_at).total_seconds() * 1000) if r.completed_at else None,
                           "bytes_out": r.bytes_out, "bytes_in": r.bytes_in} for r in rows]}  # metadata only: never the payload or result

    def _worker_rows() -> list:
        """Registered workers. The table is created by the first worker/queue that uses it, so before that: none."""
        if not inspect(store_engine).has_table(workers_table.name):
            return []
        with store_engine.begin() as c:
            return c.execute(select(workers_table)).mappings().all()

    @app.get("/api/v1/system/workers")
    def system_workers(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "env.manage")
        now = time.time()
        rows = _worker_rows()
        return {"queue": settings.queue.stats(),
                "workers": [{"id": r["id"], "host": r["host"], "pid": r["pid"], "current_run": r["current_run"],
                             "jobs_done": r["jobs_done"], "last_seen_seconds_ago": round(now - r["last_seen"], 1),
                             "alive": now - r["last_seen"] <= settings.worker_stale_seconds} for r in rows]}

    # ------------------------------------------------------------------ dashboard
    @app.get("/api/v1/dashboard")
    def dashboard(hours: int = 24, environment: Optional[str] = None, user: m.User = Depends(current_user),
                  db: Session = Depends(get_db)):
        """One read-only call. Every section is limited to what the caller may already see elsewhere:
        runs/schedules to environments where they hold execution.read, agents/workers/notifications to their
        admin permissions. A section the caller cannot see is null (not zero), so the UI can hide it."""
        hours = min(max(hours, 1), 24 * 90)
        until = _naive_now()
        ttl = settings.dashboard_cache_seconds
        if ttl > 0:  # whole-bucket timestamps so concurrent callers share one window (and one cache entry)
            until = datetime.fromtimestamp((until.replace(tzinfo=timezone.utc).timestamp() // ttl) * ttl, timezone.utc).replace(tzinfo=None)
        since = until - timedelta(hours=hours)
        envs = [e for e in db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id).order_by(m.Environment.code))]
        if environment:
            envs = [e for e in envs if e.code == environment]
            if not envs:
                raise err(404, "NOT_FOUND", f"environment '{environment}' not found")
        visible = [e for e in envs if allowed(db, user, "execution.read", e.id)]
        codes = [e.code for e in visible]
        store = exec_store()
        out: dict = {"window_hours": hours, "since": since, "until": until, "environments": [e.code for e in visible]}

        def compute_runs() -> dict:
            rows, truncated = store.runs_since(user.org_id, since, codes)
            runs_part = dash.summarise(rows, since=since, until=until)
            terr = store.target_errors([f["id"] for f in runs_part["recent_failures"] if not f["error"]])
            for f in runs_part["recent_failures"]:
                f["error"] = f["error"] or terr.get(f["id"], "")[:200]
            runs_part["truncated"] = truncated  # True => only the newest 5000 runs in the window were counted
            runs_part["records"] = store.record_totals(user.org_id, since, codes)
            act = store.active_runs(user.org_id, codes)
            runs_part["active"] = {"count": len(act), "queued": sum(a["status"] == "QUEUED" for a in act),
                                   "running": sum(a["status"] == "RUNNING" for a in act),
                                   "paused": sum(a["status"] == "PAUSED" for a in act),
                                   "oldest_seconds": int(max(((until - a["started_at"]).total_seconds() for a in act if a["started_at"]), default=0))}
            return runs_part

        if ttl > 0:  # the expensive part (up to 5000 runs aggregated in Python); keyed by who-can-see-what, never by user identity beyond that
            key = (user.org_id, hours, tuple(codes), until)
            hit = _dash_cache.get(key)
            if hit is None:
                with _dash_lock:  # single flight: when a bucket expires one caller computes and the others wait for its result instead of all recomputing
                    hit = _dash_cache.get(key)
                    if hit is None:
                        hit = _dash_cache[key] = compute_runs()
                        for k in [k for k in _dash_cache if k[3] < until - timedelta(seconds=max(ttl * 3, 30))]:
                            _dash_cache.pop(k, None)
            runs_part = copy.deepcopy(hit)
        else:
            runs_part = compute_runs()
        out["runs"] = runs_part

        # schedules (only ones in visible environments)
        vis_ids = {e.id for e in visible}
        scheds = [s for s in db.scalars(select(m.Schedule).where(m.Schedule.org_id == user.org_id)) if s.environment_id in vis_ids]
        env_code = {e.id: e.code for e in envs}
        flow_code = {f.id: f.code for f in db.scalars(select(m.Flow).where(m.Flow.org_id == user.org_id))}
        sid = {s.id for s in scheds}
        hist = [h for h in db.scalars(select(m.ScheduleRun).where(m.ScheduleRun.fired_at >= since)) if h.schedule_id in sid]
        grace = lambda s: timedelta(seconds=s.misfire_grace_seconds)
        out["schedules"] = {
            "enabled": sum(s.enabled for s in scheds), "disabled": sum(not s.enabled for s in scheds),
            "missed": sum(h.outcome == "MISSED" for h in hist), "failed": sum(h.final_status == "FAILED" for h in hist),
            "overdue": sum(1 for s in scheds if s.enabled and s.next_run_at and s.next_run_at + grace(s) < until),  # scheduler not keeping up/running
            "next": [{"id": s.id, "name": s.name, "flow": flow_code.get(s.flow_id), "environment": env_code.get(s.environment_id),
                      "next_run_at": s.next_run_at}
                     for s in sorted((s for s in scheds if s.enabled and s.next_run_at), key=lambda s: s.next_run_at)[:5]]}

        # approvals (same visibility rule as the approvals list: flow.read anywhere)
        try:
            require_any(db, user, "flow.read")
            appr.expire_stale(db, user.org_id)
            db.commit()
            pend = db.scalars(select(m.ApprovalRequest).where(m.ApprovalRequest.org_id == user.org_id, m.ApprovalRequest.status == "PENDING")).all()
            decided = {d.request_id for d in db.scalars(select(m.ApprovalDecision).where(m.ApprovalDecision.user_id == user.id))}
            out["approvals"] = {"pending": len(pend), "mine_pending": sum(r.requested_by == user.id for r in pend),
                                "awaiting_me": sum(r.requested_by != user.id and r.id not in decided
                                                   and allowed(db, user, "approval.decide", r.environment_id) for r in pend)}
        except HTTPException:
            out["approvals"] = None

        # operations: admins only
        out["agents"] = None
        if allowed(db, user, "agent.manage", None):
            now = _naive_now()
            ag = db.scalars(select(m.SecureAgent).where(m.SecureAgent.org_id == user.org_id, m.SecureAgent.status == "ACTIVE")).all()
            on = sum(1 for a in ag if a.last_heartbeat and (now - a.last_heartbeat).total_seconds() <= 60)
            out["agents"] = {"active": len(ag), "online": on, "offline": len(ag) - on,
                             "offline_names": sorted(a.name for a in ag if not (a.last_heartbeat and (now - a.last_heartbeat).total_seconds() <= 60))[:5]}
        out["workers"] = None
        if allowed(db, user, "env.manage", None):
            t = time.time()
            wr = _worker_rows()
            q = settings.queue.stats()
            out["workers"] = {"queue_ready": q["ready"], "in_flight": q["in_flight"],
                              "alive": sum(t - w["last_seen"] <= settings.worker_stale_seconds for w in wr), "registered": len(wr)}
        out["notifications"] = None
        if allowed(db, user, "notification.manage", None):
            nh = db.execute(select(m.NotificationHistory.status, func.count()).where(m.NotificationHistory.org_id == user.org_id,
                                                                                     m.NotificationHistory.created_at >= since)
                            .group_by(m.NotificationHistory.status)).all()
            by = {s: n for s, n in nh}
            out["notifications"] = {"sent": by.get("SENT", 0), "failed": by.get("FAILED", 0) + by.get("ABANDONED", 0),
                                    "pending": by.get("PENDING", 0) + by.get("SENDING", 0)}
        return out

    # ------------------------------------------------------------------ licence
    @app.get("/api/v1/licence")
    def licence_status(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Visible to every signed-in user (it explains refusals). The installed artifact itself is never returned."""
        v = lic.usage(db, user.org_id, settings.licence, exec_store(), _alive_workers())
        v["can_manage"] = allowed(db, user, "licence.manage", None)
        if not v["can_manage"]:  # others get the entitlements, not the user list
            v["usage"]["users_outside_domain"] = len(v["usage"]["users_outside_domain"])
        return v

    def _alive_workers() -> int | None:
        rows = _worker_rows()
        t = time.time()
        return sum(t - w["last_seen"] <= settings.worker_stale_seconds for w in rows) if rows else 0

    @app.post("/api/v1/licence", status_code=201)
    def install_licence(body: LicenceIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "licence.manage")
        try:
            rec, snap = lic.install(db, user.org_id, user.id, settings.licence, body.artifact)
        except lcore.LicenceError as e:
            audit(db, user, "licence.install_rejected", "licence", "", reason=e.code)  # never the artifact
            db.commit()
            raise err(422 if e.code not in ("ALREADY_INSTALLED", "OLDER_LICENCE") else 409, "LICENCE_" + e.code, e.message)
        audit(db, user, "licence.install", "licence", rec.licence_id, state=snap.state, not_after=snap.licence.not_after.isoformat() if snap.licence else None)
        db.commit()
        return lic.usage(db, user.org_id, settings.licence, exec_store(), _alive_workers())

    @app.get("/api/v1/licence/history")
    def licence_history(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require(db, user, "licence.manage")
        names = {u.id: u.email for u in db.scalars(select(m.User).where(m.User.org_id == user.org_id))}
        out = []
        for r in db.scalars(select(m.LicenceRecord).where(m.LicenceRecord.org_id == user.org_id).order_by(m.LicenceRecord.installed_at.desc())):
            st, l, why = lic._evaluate(db, user.org_id, r.artifact, settings.licence, lcore.utcnow())
            out.append({"licence_id": r.licence_id, "installed_at": r.installed_at, "installed_by": names.get(r.installed_by, "?"), "state": st,
                        "problem": why or None, "licensee": l.licensee if l else None, "not_after": l.not_after if l else None})
        for i, o in enumerate(out):
            if i == 0:
                o["current"] = True
            else:
                o["state"] = "SUPERSEDED"  # replaced by a newer install; only the newest one is ever in force
        return {"items": out}

    # ------------------------------------------------------------------ artifact storage
    @app.get("/api/v1/system/storage")
    def storage_info(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Which artifact backend this installation uses (local directory or S3-compatible object store). Never returns credentials."""
        require(db, user, "env.manage")
        st = get_store()
        return getattr(st, "describe", lambda: {"backend": type(st).__name__})()

    @app.post("/api/v1/system/storage/check")
    def storage_check(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        """Writes, reads back and deletes one small probe object, so a broken bucket/permission/endpoint is found before a run needs it."""
        require(db, user, "env.manage")
        st = get_store()
        res = getattr(st, "check", lambda: {"ok": False, "error": "this backend has no probe"})()
        audit(db, user, "storage.check", "storage", "", ok=bool(res.get("ok")), backend=getattr(st, "describe", lambda: {})().get("backend"))
        db.commit()
        return {**getattr(st, "describe", lambda: {})(), **res}

    # ------------------------------------------------------------------ files
    upload_hits: dict[str, deque] = defaultdict(deque)

    def _jsonable(v: Any) -> Any:
        if v is None or isinstance(v, (bool, int, float, str)):
            return v
        if isinstance(v, (datetime,)) or hasattr(v, "isoformat"):
            return v.isoformat()
        if isinstance(v, (bytes, bytearray)):
            return f"<{len(v)} bytes>"
        return str(v)

    def _file_load(db: Session, user: m.User, fid: str) -> tuple[m.ManagedFile, m.Environment]:
        f = db.get(m.ManagedFile, fid)
        env = db.get(m.Environment, f.environment_id) if f else None
        if not f or f.org_id != user.org_id or not env:
            raise err(404, "NOT_FOUND", "file not found")
        return f, env

    def _file_view(db: Session, f: m.ManagedFile, env_code: str, names: dict, detail: bool = False) -> dict:
        d = f.detected or {}
        ver = db.scalar(select(func.count()).select_from(m.ManagedFile).where(m.ManagedFile.org_id == f.org_id, m.ManagedFile.environment_id == f.environment_id,
                                                                              m.ManagedFile.name == f.name, m.ManagedFile.uploaded_at <= f.uploaded_at)) or 1
        out = {"id": f.id, "name": f.name, "description": f.description, "environment": env_code, "file_type": f.file_type, "size_bytes": f.size_bytes, "sha256": f.sha256,
               "uploaded_by": names.get(f.uploaded_by, "?"), "uploaded_at": f.uploaded_at, "status": f.status, "scan_status": f.scan_status, "scan_detail": f.scan_detail,
               "retention_days": f.retention_days, "expires_at": f.expires_at, "version": ver, "row_count": d.get("row_count"), "row_count_exact": d.get("row_count_exact"),
               "columns": len(d.get("columns") or []), "problems": d.get("problems") or [], "warnings": d.get("warnings") or []}
        if detail:
            out.update(detected=d, options=f.options or {}, object_ref=f.name, object_ref_exact="#" + f.id)
        return out

    @app.get("/api/v1/files/settings")
    def file_settings(user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        require_any(db, user, "file.read")
        return settings.files.public()

    @app.post("/api/v1/files", status_code=201)
    def upload_file(environment: str = Form(...), file: UploadFile = File(...), description: str = Form(""), retention_days: Optional[int] = Form(None),
                    options: str = Form(""), user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        env = env_by_code(db, user, environment)
        require(db, user, "file.upload", env)
        q, now = upload_hits[user.id], time.time()
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= settings.uploads_per_minute:
            raise err(429, "RATE_LIMITED", "too many uploads; wait a moment")
        q.append(now)
        try:
            ov = json.loads(options) if options.strip() else {}
            if not isinstance(ov, dict):
                raise ValueError
        except ValueError:
            raise err(422, "INVALID_OPTIONS", "options must be a JSON object")
        d = fsvc.tmp_dir()
        path = os.path.join(d, "upload")
        try:
            size = 0
            with open(path, "wb") as out:  # streamed in blocks with a hard cap, whatever the client declared
                while True:
                    block = file.file.read(1 << 20)
                    if not block:
                        break
                    size += len(block)
                    if size > settings.files.max_bytes:
                        raise err(413, "TOO_LARGE", f"the upload exceeds the limit of {settings.files.max_bytes / (1 << 20):.0f} MB")
                    out.write(block)
            try:
                row = fsvc.ingest(db, get_store(), org_id=user.org_id, env=env, user_id=user.id, tmp_path=path, display_name=file.filename or "", description=description,
                                  retention_days=retention_days, options=ov, settings=settings.files)
            except fvalid.FileRejected as e:
                audit(db, user, "file.rejected", "file", "", env=env.code, reason=e.code)  # the reason code only: never the content or the client's name
                db.commit()
                raise err(415 if e.code in ("UNSUPPORTED_TYPE",) else 413 if e.code == "TOO_LARGE" else 422, "FILE_" + e.code, e.message)
            except ArtifactError as e:
                raise err(503, "STORAGE_ERROR", str(e)[:200])
            audit(db, user, "file.upload", "file", row.id, env=env.code, name=row.name, size=row.size_bytes, sha256=row.sha256, type=row.file_type, status=row.status, scan=row.scan_status)
            db.commit()
            return _file_view(db, row, env.code, {user.id: user.email}, True)
        finally:
            file.file.close()
            shutil.rmtree(d, ignore_errors=True)

    @app.get("/api/v1/files")
    def list_files(environment: Optional[str] = None, q: Optional[str] = None, status: Optional[str] = None, type: Optional[str] = None, sort: str = "uploaded_at",
                   order: str = "desc", limit: int = 50, offset: int = 0, include_deleted: bool = False, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        envs = {e.id: e for e in db.scalars(select(m.Environment).where(m.Environment.org_id == user.org_id)) if allowed(db, user, "file.read", e.id)}
        if environment:
            envs = {i: e for i, e in envs.items() if e.code == environment}
        if sort not in fsvc.SORTS or order not in ("asc", "desc"):
            raise err(422, "INVALID", "sort must be one of " + ", ".join(fsvc.SORTS) + " and order asc|desc")
        qq = select(m.ManagedFile).where(m.ManagedFile.org_id == user.org_id, m.ManagedFile.environment_id.in_(list(envs)))
        if not include_deleted:
            qq = qq.where(m.ManagedFile.status.notin_(("DELETED", "EXPIRED")))
        if status:
            qq = qq.where(m.ManagedFile.status == status.upper())
        if type:
            qq = qq.where(m.ManagedFile.file_type == type.lower())
        if q:
            qq = qq.where(m.ManagedFile.name.ilike("%" + q[:100].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%", escape="\\"))
        total = db.scalar(select(func.count()).select_from(qq.subquery())) or 0
        col = fsvc.SORTS[sort]
        rows = db.scalars(qq.order_by(col.desc() if order == "desc" else col.asc(), m.ManagedFile.id).limit(max(1, min(limit, 200))).offset(max(0, offset))).all()
        names = {u.id: u.email for u in db.scalars(select(m.User).where(m.User.org_id == user.org_id))}
        return {"items": [_file_view(db, f, envs[f.environment_id].code, names) for f in rows], "total": total, "limit": limit, "offset": offset}

    @app.get("/api/v1/files/{fid}")
    def get_file_meta(fid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        f, env = _file_load(db, user, fid)
        require(db, user, "file.read", env)
        names = {u.id: u.email for u in db.scalars(select(m.User).where(m.User.org_id == user.org_id))}
        return _file_view(db, f, env.code, names, True)

    @app.get("/api/v1/files/{fid}/preview")
    def preview_file(fid: str, rows: int = 50, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        f, env = _file_load(db, user, fid)
        require(db, user, "data.preview", env)  # real data: the same environment-scoped permission as flow previews
        if f.status in ("DELETED", "EXPIRED", "QUARANTINED"):
            raise err(409, "FILE_UNAVAILABLE", f"the file is {f.status.lower()}")
        n = max(1, min(rows, 200))
        out = []
        try:
            with fsvc.local_copy(get_store(), f) as p:
                for r in file_readers.iter_rows(p, fsvc.effective_options(f)):
                    out.append({k: _jsonable(v) for k, v in r.items()})
                    if len(out) >= n:
                        break
        except ArtifactError as e:
            raise err(503, "STORAGE_ERROR", str(e)[:200])
        except Exception as e:  # noqa: BLE001 - a file that parsed at upload but not with the current options
            raise err(422, "PREVIEW_FAILED", f"the file could not be read with its current options ({type(e).__name__})")
        audit(db, user, "file.preview", "file", f.id, env=env.code, rows=len(out))
        db.commit()
        return {"columns": [c["name"] for c in (f.detected or {}).get("columns", [])], "rows": out, "truncated": (f.detected or {}).get("row_count") is None or len(out) < ((f.detected or {}).get("row_count") or 0)}

    @app.get("/api/v1/files/{fid}/download")
    def download_file(fid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        from starlette.background import BackgroundTask
        f, env = _file_load(db, user, fid)
        require(db, user, "file.download", env)
        if f.status in ("DELETED", "EXPIRED", "QUARANTINED"):
            raise err(409, "FILE_UNAVAILABLE", f"the file is {f.status.lower()}")
        d = fsvc.tmp_dir()
        path = os.path.join(d, "data")
        try:
            get_store().get_file(f.object_key, path, verify_sha256=f.sha256)  # integrity checked BEFORE a single byte is sent
        except ArtifactError as e:
            shutil.rmtree(d, ignore_errors=True)
            raise err(503 if "integrity" not in str(e) else 502, "STORAGE_ERROR" if "integrity" not in str(e) else "INTEGRITY", str(e)[:200])
        audit(db, user, "file.download", "file", f.id, env=env.code, name=f.name, bytes=f.size_bytes)
        db.commit()

        def blocks():
            with open(path, "rb") as fh:
                for b in iter(lambda: fh.read(1 << 20), b""):
                    yield b
        ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", f.name) or "download"
        from urllib.parse import quote
        headers = {"Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(f.name)}", "Content-Length": str(os.path.getsize(path)),
                   "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'; sandbox",
                   "X-UDI-SHA256": f.sha256}
        return StreamingResponse(blocks(), media_type="application/octet-stream", headers=headers, background=BackgroundTask(shutil.rmtree, d, True))

    @app.patch("/api/v1/files/{fid}")
    def update_file(fid: str, body: FileOptionsIn, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        f, env = _file_load(db, user, fid)
        require(db, user, "file.upload", env)
        if f.status in ("DELETED", "EXPIRED"):
            raise err(409, "FILE_UNAVAILABLE", f"the file is {f.status.lower()}")
        if body.description is not None:
            f.description = body.description.strip()
        if body.retention_days is not None:
            if body.retention_days > settings.files.retention_max_days:
                raise err(422, "BAD_RETENTION", f"retention is limited to {settings.files.retention_max_days} days")
            f.retention_days, f.expires_at = body.retention_days, f.uploaded_at + timedelta(days=body.retention_days)
        if body.options is not None:
            ov = body.options
            bad = [k for k in ov if k not in fsvc.OVERRIDE_KEYS or k == "file_type"]
            if bad:
                raise err(422, "INVALID_OPTIONS", "unknown option(s): " + ", ".join(sorted(bad)))
            import codecs
            if ov.get("encoding"):
                try:
                    codecs.lookup(str(ov["encoding"]))
                except LookupError:
                    raise err(422, "INVALID_OPTIONS", f"unknown encoding '{ov['encoding']}'")
            if ov.get("delimiter") is not None and (not isinstance(ov["delimiter"], str) or len(ov["delimiter"].replace("\\t", "\t")) != 1):
                raise err(422, "INVALID_OPTIONS", "the delimiter must be a single character")
            if ov.get("null_tokens") is not None and (not isinstance(ov["null_tokens"], list) or len(ov["null_tokens"]) > 20 or not all(isinstance(x, str) and len(x) <= 30 for x in ov["null_tokens"])):
                raise err(422, "INVALID_OPTIONS", "null_tokens must be a list of at most 20 short strings")
            if ov.get("has_header") is not None and not isinstance(ov["has_header"], bool):
                raise err(422, "INVALID_OPTIONS", "has_header must be true or false")
            try:
                fsvc.redetect(db, get_store(), f, ov)
            except fvalid.FileRejected as e:
                raise err(422, "FILE_" + e.code, e.message)
            except ArtifactError as e:
                raise err(503, "STORAGE_ERROR", str(e)[:200])
        audit(db, user, "file.update", "file", f.id, env=env.code, options=sorted((body.options or {}).keys()), retention_days=body.retention_days)
        db.commit()
        names = {u.id: u.email for u in db.scalars(select(m.User).where(m.User.org_id == user.org_id))}
        return _file_view(db, f, env.code, names, True)

    @app.post("/api/v1/files/{fid}/rescan")
    def rescan_file(fid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        f, env = _file_load(db, user, fid)
        require(db, user, "file.upload", env)
        if f.status in ("DELETED", "EXPIRED"):
            raise err(409, "FILE_UNAVAILABLE", f"the file is {f.status.lower()}")
        try:
            fsvc.rescan(db, get_store(), f, settings.files)
        except ArtifactError as e:
            raise err(503, "STORAGE_ERROR", str(e)[:200])
        audit(db, user, "file.rescan", "file", f.id, env=env.code, scan=f.scan_status, status=f.status)
        db.commit()
        names = {u.id: u.email for u in db.scalars(select(m.User).where(m.User.org_id == user.org_id))}
        return _file_view(db, f, env.code, names, True)

    @app.delete("/api/v1/files/{fid}")
    def delete_file(fid: str, user: m.User = Depends(current_user), db: Session = Depends(get_db)):
        f, env = _file_load(db, user, fid)
        require(db, user, "file.delete", env)
        if f.status in ("DELETED", "EXPIRED"):
            raise err(409, "FILE_UNAVAILABLE", f"the file is already {f.status.lower()}")
        try:
            fsvc.delete(db, get_store(), f)
        except ArtifactError as e:
            raise err(503, "STORAGE_ERROR", str(e)[:200])
        audit(db, user, "file.delete", "file", f.id, env=env.code, name=f.name, sha256=f.sha256)
        db.commit()
        return {"id": f.id, "status": f.status}

    # ------------------------------------------------------------------ audit
    @app.get("/api/v1/audit")
    def audit_log(action: Optional[str] = None, limit: int = 100, user: m.User = Depends(current_user),
                  db: Session = Depends(get_db)):
        require(db, user, "audit.read")
        q = select(m.AuditEvent).where(m.AuditEvent.org_id == user.org_id).order_by(m.AuditEvent.at.desc())
        if action:
            q = q.where(m.AuditEvent.action == action)
        rows = db.scalars(q.limit(min(limit, 500))).all()
        return {"items": [{"at": r.at, "actor_id": r.actor_id, "action": r.action, "entity": r.entity_type,
                           "entity_id": r.entity_id, "environment": r.environment_code, "detail": r.detail}
                          for r in rows]}

    @app.get("/healthz")
    def health():
        """Liveness: the process is up. Deliberately does not touch the database (a database outage must not make an orchestrator restart healthy API processes)."""
        return {"status": "ok"}

    @app.get("/readyz")
    def ready():
        """Readiness: this process can serve requests, i.e. the database answers. Unauthenticated, and says nothing about WHY it is not ready (the log has the detail)."""
        try:
            with engine.connect() as c:
                c.exec_driver_sql("SELECT 1")
        except Exception:  # noqa: BLE001
            log_ready.warning("readiness check failed: database unreachable", exc_info=True)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ready"}

    return app

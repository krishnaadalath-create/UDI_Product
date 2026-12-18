"""Platform schema (identity, connections, flows, governance). Portable: JSONB on PostgreSQL, JSON elsewhere."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, event)
from sqlalchemy import false as sa_false
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

JSONType = JSON().with_variant(JSONB(), "postgresql")


def _id() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # stored as UTC


class Base(DeclarativeBase):
    pass


class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))


class Environment(Base):
    __tablename__ = "environments"
    __table_args__ = (UniqueConstraint("org_id", "code"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    code: Mapped[str] = mapped_column(String(32))  # DEV / TEST / PROD
    name: Mapped[str] = mapped_column(String(200))
    execution_policy: Mapped[dict] = mapped_column(JSONType, default=dict)


class Permission(Base):
    __tablename__ = "permissions"
    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    description: Mapped[str] = mapped_column(String(200), default="")


class Role(Base):
    __tablename__ = "roles"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    permissions: Mapped[list["RolePermission"]] = relationship(cascade="all, delete-orphan", lazy="selectin")


class RolePermission(Base):
    __tablename__ = "role_permissions"
    role_id: Mapped[str] = mapped_column(ForeignKey("roles.id"), primary_key=True)
    permission_code: Mapped[str] = mapped_column(ForeignKey("permissions.code"), primary_key=True)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    email: Mapped[str] = mapped_column(String(320), unique=True)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    password_hash: Mapped[str] = mapped_column(String(300), default="")  # empty => SSO-only
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # sessions issued before this are rejected


class UserRoleAssignment(Base):
    """environment_id NULL => role applies in every environment."""
    __tablename__ = "user_role_assignments"
    __table_args__ = (UniqueConstraint("user_id", "role_id", "environment_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    role_id: Mapped[str] = mapped_column(ForeignKey("roles.id"))
    environment_id: Mapped[str | None] = mapped_column(ForeignKey("environments.id"), nullable=True)


class Connection(Base):
    """Logical connection: identity + type only. Endpoint/credentials live per environment."""
    __tablename__ = "connections"
    __table_args__ = (UniqueConstraint("org_id", "code"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    code: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200))
    connector_type: Mapped[str] = mapped_column(String(64))


class SecureAgent(Base):
    """A customer-network agent. Its PRIVATE key never leaves the customer; we keep only the public key(s)."""
    __tablename__ = "secure_agents"
    __table_args__ = (UniqueConstraint("org_id", "name"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")  # ACTIVE | REVOKED
    public_key: Mapped[str] = mapped_column(Text)  # base64 raw Ed25519
    prev_public_key: Mapped[str | None] = mapped_column(Text, nullable=True)  # valid until prev_valid_until (rotation overlap)
    prev_valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    version: Mapped[str] = mapped_column(String(32), default="")
    hostname: Mapped[str] = mapped_column(String(200), default="")
    platform: Mapped[str] = mapped_column(String(100), default="")
    info: Mapped[dict] = mapped_column(JSONType, default=dict)  # last heartbeat details (no secrets)
    last_heartbeat: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    key_rotated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AgentEnrollment(Base):
    """One-time enrolment token (only its hash is stored)."""
    __tablename__ = "agent_enrollments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    name: Mapped[str] = mapped_column(String(200))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class AgentNonce(Base):
    """Replay protection: a (agent, nonce) pair is accepted once within the timestamp window."""
    __tablename__ = "agent_nonces"
    agent_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    nonce: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class AgentRpc(Base):
    """A signed instruction for an agent and its outcome. Payload/result carry connector traffic (never agent secrets)."""
    __tablename__ = "agent_rpcs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    agent_id: Mapped[str] = mapped_column(ForeignKey("secure_agents.id"), index=True)
    org_id: Mapped[str] = mapped_column(String(36))
    op: Mapped[str] = mapped_column(String(32))
    connector_type: Mapped[str] = mapped_column(String(32), default="")
    destination: Mapped[str] = mapped_column(String(300), default="")  # host label for the activity view
    payload: Mapped[str] = mapped_column(Text)  # the signed instruction (JSON)
    status: Mapped[str] = mapped_column(String(16), default="PENDING", index=True)  # PENDING DELIVERED DONE FAILED EXPIRED
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    bytes_out: Mapped[int] = mapped_column(Integer, default=0)
    bytes_in: Mapped[int] = mapped_column(Integer, default=0)


class ConnectionEnvConfig(Base):
    __tablename__ = "connection_environment_configs"
    __table_args__ = (UniqueConstraint("connection_id", "environment_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    connection_id: Mapped[str] = mapped_column(ForeignKey("connections.id"))
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"))
    settings: Mapped[dict] = mapped_column(JSONType, default=dict)  # non-secret only
    secret_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="UNTESTED")
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("secure_agents.id"), nullable=True)  # run via this Secure Agent
    secret_refs: Mapped[dict] = mapped_column(JSONType, default=dict)  # name -> reference resolved ON THE AGENT; never values
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Flow(Base):
    __tablename__ = "flows"
    __table_args__ = (UniqueConstraint("org_id", "code"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    code: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))


class FlowVersion(Base):
    """Draft (mutable) -> published (immutable) -> retired. Definition never changes once published."""
    __tablename__ = "flow_versions"
    __table_args__ = (UniqueConstraint("flow_id", "version"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    flow_id: Mapped[str] = mapped_column(ForeignKey("flows.id"))
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="DRAFT")
    definition: Mapped[dict] = mapped_column(JSONType)
    checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    published_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class FlowDeployment(Base):
    __tablename__ = "flow_deployments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    flow_version_id: Mapped[str] = mapped_column(ForeignKey("flow_versions.id"))
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"))
    deployed_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    deployed_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    # History. The ACTIVE version of a flow in an environment is its newest deployment record (so a rollback is just a newer record).
    via: Mapped[str] = mapped_column(String(16), default="deploy", server_default="deploy")  # deploy | promote
    from_environment_id: Mapped[str | None] = mapped_column(ForeignKey("environments.id"), nullable=True)  # promoted from (the stage before)
    rollback: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    note: Mapped[str] = mapped_column(Text, default="", server_default="")
    approval_request_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class PromotionPath(Base):
    """The ordered stages a version moves through (e.g. DEV, TEST, PROD) for one organisation. No row = the legacy default
    DEV -> TEST -> PROD for the environments that exist. A stage can only receive a version already deployed to the stage before it."""
    __tablename__ = "promotion_paths"
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), primary_key=True)
    stages: Mapped[list] = mapped_column(JSONType, default=list)
    require_successful_run: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())  # must have SUCCEEDED in the previous stage
    updated_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApprovalPolicy(Base):
    """Deploying to this environment needs N distinct approvers (none of them the requester)."""
    __tablename__ = "approval_policies"
    __table_args__ = (UniqueConstraint("org_id", "environment_id", "action"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"))
    action: Mapped[str] = mapped_column(String(32), default="deploy")
    required_approvals: Mapped[int] = mapped_column(Integer, default=1)
    ttl_hours: Mapped[int] = mapped_column(Integer, default=72)
    updated_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class PublishApprovalPolicy(Base):
    """Publishing a draft needs N distinct approvers (none of them the requester). One row per organisation: publishing is
    not environment-specific, and the primary key makes 'at most one policy' a database fact."""
    __tablename__ = "publish_approval_policies"
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), primary_key=True)
    required_approvals: Mapped[int] = mapped_column(Integer, default=1)
    ttl_hours: Mapped[int] = mapped_column(Integer, default=72)
    updated_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ApprovalRequest(Base):
    """PENDING -> APPROVED -> CONSUMED (by the deployment or the publish it authorises), or REJECTED / CANCELLED / EXPIRED.
    action=deploy: bound to one immutable published version + environment. action=publish: bound to one DRAFT's exact definition
    (checksum), no environment; editing the draft cancels the request."""
    __tablename__ = "approval_requests"
    __table_args__ = (UniqueConstraint("active_key"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    action: Mapped[str] = mapped_column(String(32), default="deploy")
    flow_version_id: Mapped[str] = mapped_column(ForeignKey("flow_versions.id"))
    environment_id: Mapped[str | None] = mapped_column(ForeignKey("environments.id"), nullable=True)  # NULL for action=publish (org-level)
    checksum: Mapped[str] = mapped_column(String(64))
    requested_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    required_approvals: Mapped[int] = mapped_column(Integer, default=1)  # snapshot of the policy at request time
    active_key: Mapped[str | None] = mapped_column(String(100), nullable=True)  # "<version>:<env>" while PENDING/APPROVED: at most one live request
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    consumed_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class ApprovalDecision(Base):
    __tablename__ = "approval_decisions"
    __table_args__ = (UniqueConstraint("request_id", "user_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    request_id: Mapped[str] = mapped_column(ForeignKey("approval_requests.id"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    decision: Mapped[str] = mapped_column(String(8))  # APPROVE | REJECT
    comment: Mapped[str] = mapped_column(Text, default="")
    at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class MappingTemplate(Base):
    """A reusable, versioned set of field mappings. Versions are immutable; flows pin an explicit version."""
    __tablename__ = "mapping_templates"
    __table_args__ = (UniqueConstraint("org_id", "code"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    code: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class MappingTemplateVersion(Base):
    __tablename__ = "mapping_template_versions"
    __table_args__ = (UniqueConstraint("template_id", "version"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    template_id: Mapped[str] = mapped_column(ForeignKey("mapping_templates.id"))
    version: Mapped[int] = mapped_column(Integer)
    mappings: Mapped[list] = mapped_column(JSONType)
    keep_unmapped: Mapped[bool] = mapped_column(Boolean, default=False)
    checksum: Mapped[str] = mapped_column(String(64))
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class AuditEvent(Base):
    """Append-only from the application's perspective (enforced by ORM guards below)."""
    __tablename__ = "audit_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    actor_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    action: Mapped[str] = mapped_column(String(100))
    entity_type: Mapped[str] = mapped_column(String(64), default="")
    entity_id: Mapped[str] = mapped_column(String(100), default="")
    environment_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    detail: Mapped[dict] = mapped_column(JSONType, default=dict)
    at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Schedule(Base):
    """Recurring trigger for one flow in one environment. next_run_at is claimed with compare-and-swap by the
    scheduler so several scheduler instances can run without double-firing."""
    __tablename__ = "schedules"
    __table_args__ = (UniqueConstraint("org_id", "environment_id", "name"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"))
    flow_id: Mapped[str] = mapped_column(ForeignKey("flows.id"))
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(16))  # interval | cron | calendar
    spec: Mapped[dict] = mapped_column(JSONType, default=dict)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    pinned_version: Mapped[int | None] = mapped_column(Integer, nullable=True)  # NULL => latest deployed in the env
    blackouts: Mapped[list] = mapped_column(JSONType, default=list)
    retry: Mapped[dict] = mapped_column(JSONType, default=dict)  # {max_retries, delay_seconds}
    misfire_grace_seconds: Mapped[int] = mapped_column(Integer, default=300)
    anchor: Mapped[datetime] = mapped_column(DateTime, default=_now)  # interval schedules count from here
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ScheduleRun(Base):
    """One row per fire decision: what was due, what the scheduler did about it, and how it ended."""
    __tablename__ = "schedule_runs"
    __table_args__ = (UniqueConstraint("schedule_id", "scheduled_for", "origin"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    schedule_id: Mapped[str] = mapped_column(ForeignKey("schedules.id", ondelete="CASCADE"))
    scheduled_for: Mapped[datetime] = mapped_column(DateTime)
    origin: Mapped[str] = mapped_column(String(16), default="SCHEDULED")  # SCHEDULED | MANUAL
    outcome: Mapped[str] = mapped_column(String(24), default="CLAIMED")
    detail: Mapped[str] = mapped_column(Text, default="")
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    fired_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    retries_used: Mapped[int] = mapped_column(Integer, default=0)
    last_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    settled: Mapped[bool] = mapped_column(Boolean, default=False)
    final_status: Mapped[str | None] = mapped_column(String(24), nullable=True)


class Trigger(Base):
    """API trigger: an external system POSTs with a bearer token to start a flow. Only a hash of the token is kept."""
    __tablename__ = "execution_triggers"
    __table_args__ = (UniqueConstraint("org_id", "environment_id", "name"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"))
    flow_id: Mapped[str] = mapped_column(ForeignKey("flows.id"))
    name: Mapped[str] = mapped_column(String(200))
    token_hash: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    pinned_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_fired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class NotificationConfig(Base):
    """A destination (email / Teams / webhook) plus what it subscribes to. Secrets (webhook URL, SMTP password,
    signing key) live in the secrets store under secret_ref; `settings` holds non-secret fields only."""
    __tablename__ = "notification_configs"
    __table_args__ = (UniqueConstraint("org_id", "name"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(16))  # email | teams | webhook
    settings: Mapped[dict] = mapped_column(JSONType, default=dict)
    secret_ref: Mapped[str | None] = mapped_column(String(300), nullable=True)
    events: Mapped[list] = mapped_column(JSONType, default=list)
    environments: Mapped[list] = mapped_column(JSONType, default=list)  # [] = all
    flows: Mapped[list] = mapped_column(JSONType, default=list)  # [] = all
    throttle_seconds: Mapped[int] = mapped_column(Integer, default=300)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class NotificationHistory(Base):
    """Outbox + delivery log. One row per (channel, event). The payload holds run metadata only - never row data."""
    __tablename__ = "notification_history"
    __table_args__ = (UniqueConstraint("config_id", "dedupe_key"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    config_id: Mapped[str] = mapped_column(ForeignKey("notification_configs.id", ondelete="CASCADE"))
    org_id: Mapped[str] = mapped_column(String(36), index=True)
    event: Mapped[str] = mapped_column(String(48))
    dedupe_key: Mapped[str] = mapped_column(String(300))
    throttle_key: Mapped[str] = mapped_column(String(300), default="")
    status: Mapped[str] = mapped_column(String(16), default="PENDING", index=True)  # PENDING SENDING SENT FAILED ABANDONED SUPPRESSED
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LicenceRecord(Base):
    """An installed, vendor-signed licence artifact. Append-only: the newest row is the active one. The artifact is
    RE-VERIFIED on every use; nothing derived from it is stored as authoritative."""
    __tablename__ = "licences"
    __table_args__ = (UniqueConstraint("org_id", "licence_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_id)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    licence_id: Mapped[str] = mapped_column(String(100))
    artifact: Mapped[str] = mapped_column(Text)
    installed_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    installed_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class ImmutableError(Exception):
    pass


@event.listens_for(AuditEvent, "before_update")
def _no_audit_update(*_a):
    raise ImmutableError("audit events are append-only")


@event.listens_for(AuditEvent, "before_delete")
def _no_audit_delete(*_a):
    raise ImmutableError("audit events are append-only")


@event.listens_for(MappingTemplateVersion, "before_update")
def _template_version_immutable(*_a):
    raise ImmutableError("mapping template versions are immutable")


@event.listens_for(MappingTemplateVersion, "before_delete")
def _template_version_nodelete(*_a):
    raise ImmutableError("mapping template versions cannot be deleted")


@event.listens_for(FlowVersion, "before_update")
def _published_immutable(_m, _c, target: FlowVersion):
    from sqlalchemy import inspect
    st = inspect(target)
    old_status = st.committed_state.get("status", target.status)
    if old_status not in ("PUBLISHED", "RETIRED"):
        return
    changed = {a.key for a in st.attrs if a.history.has_changes()}
    if changed - {"status"}:
        raise ImmutableError("published flow versions are immutable")
    if "status" in changed and not (old_status == "PUBLISHED" and target.status == "RETIRED"):
        raise ImmutableError("invalid status transition for a published version")


@event.listens_for(LicenceRecord, "before_update")
def _licence_immutable(*_a):
    raise ImmutableError("installed licences are append-only")


@event.listens_for(LicenceRecord, "before_delete")
def _licence_nodelete(*_a):
    raise ImmutableError("installed licences cannot be deleted")

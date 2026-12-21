"""Deployment approval workflow. Pure DB logic (no HTTP): the API wraps it.

Rules (decisions #39-43): a policy on an environment requires N distinct approvers; the requester can never approve their own request; any rejection
ends it; an approval is bound to ONE immutable version (its checksum), expires, and is consumed exactly once by the deployment it authorises
(compare-and-swap inside the deployment's transaction)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from udi.platform import models as m

LIVE = ("PENDING", "APPROVED")
PUBLISH_KEY = "{vid}:publish"


class ApprovalError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def policy_for(db: Session, org_id: str, env_id: str, action: str = "deploy") -> m.ApprovalPolicy | None:
    return db.scalar(select(m.ApprovalPolicy).where(m.ApprovalPolicy.org_id == org_id, m.ApprovalPolicy.environment_id == env_id,
                                                    m.ApprovalPolicy.action == action))


def expire_stale(db: Session, org_id: str | None = None) -> int:
    q = update(m.ApprovalRequest).where(m.ApprovalRequest.status.in_(LIVE), m.ApprovalRequest.expires_at <= now())
    if org_id:
        q = q.where(m.ApprovalRequest.org_id == org_id)
    probe = select(m.ApprovalRequest.id).where(m.ApprovalRequest.status.in_(LIVE), m.ApprovalRequest.expires_at <= now())
    if org_id:
        probe = probe.where(m.ApprovalRequest.org_id == org_id)
    if db.execute(probe.limit(1)).first() is None:  # reads (dashboard, approval lists) must not take the database's write lock when there is nothing to expire
        return 0
    n = db.execute(q.values(status="EXPIRED", active_key=None, decided_at=now())).rowcount
    return n or 0


def live_request(db: Session, version_id: str, env_id: str) -> m.ApprovalRequest | None:
    expire_stale(db)
    return db.scalar(select(m.ApprovalRequest).where(m.ApprovalRequest.active_key == f"{version_id}:{env_id}"))


def publish_policy(db: Session, org_id: str) -> m.PublishApprovalPolicy | None:
    return db.get(m.PublishApprovalPolicy, org_id)


def live_publish_request(db: Session, version_id: str) -> m.ApprovalRequest | None:
    expire_stale(db)
    return db.scalar(select(m.ApprovalRequest).where(m.ApprovalRequest.active_key == PUBLISH_KEY.format(vid=version_id)))


def create_publish_request(db: Session, *, org_id: str, version: m.FlowVersion, checksum: str, requester: m.User, reason: str) -> m.ApprovalRequest:
    pol = publish_policy(db, org_id)
    if not pol:
        raise ApprovalError(409, "NO_APPROVAL_NEEDED", "publishing has no approval policy: publish directly")
    if version.status != "DRAFT":
        raise ApprovalError(409, "NOT_DRAFT", "only a draft can be submitted for publishing")
    if live_publish_request(db, version.id):
        raise ApprovalError(409, "REQUEST_EXISTS", "there is already an open approval request to publish this draft")
    r = m.ApprovalRequest(org_id=org_id, action="publish", flow_version_id=version.id, environment_id=None, checksum=checksum,
                          requested_by=requester.id, reason=reason.strip(), status="PENDING", required_approvals=pol.required_approvals,
                          active_key=PUBLISH_KEY.format(vid=version.id), expires_at=now() + timedelta(hours=pol.ttl_hours))
    db.add(r)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ApprovalError(409, "REQUEST_EXISTS", "there is already an open approval request to publish this draft")
    return r


def consume_for_publish(db: Session, *, org_id: str, version: m.FlowVersion, checksum: str, user: m.User) -> m.ApprovalRequest | None:
    """Inside the publish transaction. None when no policy; the consumed request when approved; APPROVAL_REQUIRED otherwise.
    `checksum` is the draft's definition checksum NOW, so an approval never covers anything but what the approvers saw."""
    if not publish_policy(db, org_id):
        return None
    r = live_publish_request(db, version.id)
    detail = {"request_id": r.id, "request_status": r.status} if r else {}
    if not r or r.status != "APPROVED":
        raise ApprovalError(409, "APPROVAL_REQUIRED", "publishing needs approval" + (f" (request is {r.status})" if r else ": request one first"), **detail)
    if r.checksum != checksum:
        raise ApprovalError(409, "VERSION_CHANGED", "the draft changed after it was approved", **detail)
    n = db.execute(update(m.ApprovalRequest).where(m.ApprovalRequest.id == r.id, m.ApprovalRequest.status == "APPROVED")
                   .values(status="CONSUMED", active_key=None, consumed_at=now(), consumed_by=user.id)).rowcount
    if not n:
        raise ApprovalError(409, "APPROVAL_REQUIRED", "the approval was already used", request_id=r.id)
    return r


def cancel_for_draft_edit(db: Session, version_id: str) -> list[str]:
    """The draft is about to change: any open publish request for it no longer describes it. Returns the cancelled request ids."""
    rows = db.scalars(select(m.ApprovalRequest).where(m.ApprovalRequest.active_key == PUBLISH_KEY.format(vid=version_id))).all()
    ids = []
    for r in rows:
        if db.execute(update(m.ApprovalRequest).where(m.ApprovalRequest.id == r.id, m.ApprovalRequest.status.in_(LIVE))
                      .values(status="CANCELLED", active_key=None, decided_at=now())).rowcount:
            ids.append(r.id)
    return ids


def create_request(db: Session, *, org_id: str, version: m.FlowVersion, env: m.Environment, requester: m.User, reason: str) -> m.ApprovalRequest:
    pol = policy_for(db, org_id, env.id)
    if not pol:
        raise ApprovalError(409, "NO_APPROVAL_NEEDED", f"{env.code} has no approval policy: deploy directly")
    if version.status != "PUBLISHED" or not version.checksum:
        raise ApprovalError(409, "NOT_PUBLISHED", "only published versions can be deployed")
    from udi.platform import promotion as promo  # late import: promotion reads approval state
    cur = promo.active(db, version.flow_id, env.id)
    if cur and cur[1].id == version.id:  # only the ACTIVE version is "already deployed": an older one can be re-deployed as a rollback
        raise ApprovalError(409, "ALREADY_DEPLOYED", f"this version is already the active version in {env.code}")
    if live_request(db, version.id, env.id):
        raise ApprovalError(409, "REQUEST_EXISTS", "there is already an open approval request for this version and environment")
    r = m.ApprovalRequest(org_id=org_id, action="deploy", flow_version_id=version.id, environment_id=env.id, checksum=version.checksum,
                          requested_by=requester.id, reason=reason.strip(), status="PENDING", required_approvals=pol.required_approvals,
                          active_key=f"{version.id}:{env.id}", expires_at=now() + timedelta(hours=pol.ttl_hours))
    db.add(r)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ApprovalError(409, "REQUEST_EXISTS", "there is already an open approval request for this version and environment")
    return r


def _load(db: Session, org_id: str, rid: str) -> m.ApprovalRequest:
    expire_stale(db, org_id)
    r = db.get(m.ApprovalRequest, rid)
    if not r or r.org_id != org_id:
        raise ApprovalError(404, "NOT_FOUND", "approval request not found")
    return r


def decide(db: Session, *, org_id: str, rid: str, user: m.User, decision: str, comment: str, can_decide: bool,
           current_checksum: str | None = None) -> m.ApprovalRequest:
    """Record one decision. Returns the request in its new state. `can_decide`: the caller holds approval.decide in the request's environment."""
    r = _load(db, org_id, rid)
    if not can_decide:
        raise ApprovalError(403, "FORBIDDEN", "missing permission 'approval.decide' in this environment")
    if r.status != "PENDING":
        raise ApprovalError(409, "NOT_PENDING", f"request is {r.status}, not pending")
    if r.requested_by == user.id:
        raise ApprovalError(403, "SELF_APPROVAL", "you cannot decide your own request: another person must")
    v = db.get(m.FlowVersion, r.flow_version_id)
    if decision == "APPROVE":
        if r.action == "publish":  # the draft's CURRENT definition must still be what was requested
            if v.status != "DRAFT" or current_checksum != r.checksum:
                raise ApprovalError(409, "VERSION_CHANGED", "the draft no longer matches what was requested")
        elif v.status != "PUBLISHED" or v.checksum != r.checksum:
            raise ApprovalError(409, "VERSION_CHANGED", "the version no longer matches what was requested")
    db.add(m.ApprovalDecision(request_id=r.id, user_id=user.id, decision=decision, comment=comment.strip()))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ApprovalError(409, "ALREADY_DECIDED", "you have already decided this request")
    db.commit()  # the decision is durable before the tally, so concurrent approvers both see each other
    if decision == "REJECT":
        db.execute(update(m.ApprovalRequest).where(m.ApprovalRequest.id == r.id, m.ApprovalRequest.status == "PENDING")
                   .values(status="REJECTED", active_key=None, decided_at=now()))
    else:
        n = db.scalar(select(func.count()).select_from(m.ApprovalDecision).where(m.ApprovalDecision.request_id == r.id, m.ApprovalDecision.decision == "APPROVE"))
        rejected = db.scalar(select(func.count()).select_from(m.ApprovalDecision).where(m.ApprovalDecision.request_id == r.id, m.ApprovalDecision.decision == "REJECT"))
        if n >= r.required_approvals and not rejected:
            db.execute(update(m.ApprovalRequest).where(m.ApprovalRequest.id == r.id, m.ApprovalRequest.status == "PENDING")
                       .values(status="APPROVED", decided_at=now()))
    db.commit()
    db.refresh(r)
    return r


def cancel(db: Session, *, org_id: str, rid: str, user: m.User, is_admin: bool) -> m.ApprovalRequest:
    r = _load(db, org_id, rid)
    if r.requested_by != user.id and not is_admin:
        raise ApprovalError(403, "FORBIDDEN", "only the requester (or an environment administrator) can cancel a request")
    n = db.execute(update(m.ApprovalRequest).where(m.ApprovalRequest.id == r.id, m.ApprovalRequest.status.in_(LIVE))
                   .values(status="CANCELLED", active_key=None, decided_at=now())).rowcount
    if not n:
        raise ApprovalError(409, "NOT_OPEN", f"request is already {r.status}")
    db.commit()
    db.refresh(r)
    return r


def consume_for_deploy(db: Session, *, org_id: str, version: m.FlowVersion, env: m.Environment, user: m.User) -> m.ApprovalRequest | None:
    """Called inside the deployment's transaction. Returns None when the environment needs no approval, the consumed request when it does,
    and raises APPROVAL_REQUIRED when approval is needed but missing. The state change is a CAS, so one approval authorises one deployment."""
    if not policy_for(db, org_id, env.id):
        return None
    r = live_request(db, version.id, env.id)
    detail = {"request_id": r.id, "request_status": r.status} if r else {}
    if not r or r.status != "APPROVED":
        raise ApprovalError(409, "APPROVAL_REQUIRED", f"deploying to {env.code} needs approval" + (f" (request is {r.status})" if r else ": request one first"), **detail)
    if version.checksum != r.checksum:
        raise ApprovalError(409, "VERSION_CHANGED", "the version no longer matches the approved one")
    n = db.execute(update(m.ApprovalRequest).where(m.ApprovalRequest.id == r.id, m.ApprovalRequest.status == "APPROVED")
                   .values(status="CONSUMED", active_key=None, consumed_at=now(), consumed_by=user.id)).rowcount
    if not n:
        raise ApprovalError(409, "APPROVAL_REQUIRED", "the approval was already used", request_id=r.id)
    return r


def definition_diff(old: dict | None, new: dict) -> dict:
    """What changed relative to the version currently deployed there (node ids and their configuration)."""
    def idx(d):
        return {n.get("id"): n for n in (d or {}).get("nodes", []) if isinstance(n, dict)}
    a, b = idx(old), idx(new)
    return {"added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)),
            "changed": sorted(k for k in set(a) & set(b) if a[k] != b[k]), "baseline": old is not None}

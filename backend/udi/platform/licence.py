"""Licence enforcement for one organisation. The signed artifact is re-verified on every check (cheap), so a
tampered or replaced database row cannot grant anything: the signature must verify against the product's trusted
public keys, the licence must name THIS organisation, and the dates are evaluated against the server clock.

Enforcement ON (the production default, see LicenceConfig.from_env): no valid licence => features that consume
capacity are refused (execute, deploy, create connection/environment, add users). Reading, designing and
administering the licence itself keep working, so an expired customer can always install a renewal."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from udi.licensing import core
from udi.platform import models as m

ACTIVE_STATES = ("ACTIVE", "GRACE")


@dataclass(frozen=True)
class LicenceConfig:
    public_keys: tuple[str, ...] = ()
    enforce: bool = False  # direct construction (tests, dev scripts) is off; the real entrypoints use from_env()

    @staticmethod
    def from_env(env=os.environ) -> "LicenceConfig":
        keys = [k.strip() for k in env.get("UDI_LICENCE_PUBLIC_KEYS", "").split(",") if k.strip()]
        f = env.get("UDI_LICENCE_PUBLIC_KEY_FILE")
        if f and os.path.exists(f):
            keys += [ln.strip() for ln in open(f, encoding="utf-8").read().splitlines() if ln.strip() and not ln.startswith("#")]
        # Enforcement is ON unless explicitly switched off (dev only). Missing keys then simply means nothing can be installed.
        return LicenceConfig(tuple(keys), env.get("UDI_LICENCE_ENFORCEMENT", "on").lower() != "off")


class LicenceBlock(Exception):
    """A refusal. `code`: LICENCE_REQUIRED | LICENCE_LIMIT | LICENCE_CONNECTOR | LICENCE_DOMAIN."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class Snapshot:
    state: str  # UNLICENSED | INVALID | NOT_YET_VALID | ACTIVE | GRACE | EXPIRED
    licence: core.Licence | None = None
    problem: str = ""
    record: m.LicenceRecord | None = None

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES and self.licence is not None


def _evaluate(db: Session, org_id: str, artifact: str, cfg: LicenceConfig, now: datetime) -> tuple[str, core.Licence | None, str]:
    try:
        lic = core.verify(artifact, list(cfg.public_keys))
    except core.LicenceError as e:
        return "INVALID", None, f"{e.code}: {e.message}"
    org = db.get(m.Organization, org_id)
    if not org or org.code != lic.org_code:
        return "INVALID", lic, "ORG_MISMATCH: this licence was issued for a different organisation"
    return core.state(lic, now), lic, ""


def snapshot(db: Session, org_id: str, cfg: LicenceConfig, now: datetime | None = None) -> Snapshot:
    row = db.scalars(select(m.LicenceRecord).where(m.LicenceRecord.org_id == org_id).order_by(m.LicenceRecord.installed_at.desc())).first()
    if not row:
        return Snapshot("UNLICENSED")
    st, lic, why = _evaluate(db, org_id, row.artifact, cfg, now or core.utcnow())
    return Snapshot(st, lic if st != "INVALID" else None, why, row)


def _need(snap: Snapshot, what: str) -> core.Licence:
    if snap.active:
        return snap.licence  # type: ignore[return-value]
    why = {"UNLICENSED": "no licence is installed", "INVALID": f"the installed licence is not valid ({snap.problem})",
           "NOT_YET_VALID": "the licence is not valid yet", "EXPIRED": "the licence has expired"}.get(snap.state, "the licence is not active")
    raise LicenceBlock("LICENCE_REQUIRED", f"cannot {what}: {why}")


def require_active(db: Session, org_id: str, cfg: LicenceConfig, what: str) -> core.Licence | None:
    if not cfg.enforce:
        return None
    return _need(snapshot(db, org_id, cfg), what)


def check_environment_create(db: Session, org_id: str, cfg: LicenceConfig) -> None:
    lic = require_active(db, org_id, cfg, "create an environment")
    if lic:
        n = db.scalar(select(func.count()).select_from(m.Environment).where(m.Environment.org_id == org_id)) or 0
        if n >= lic.max_environments:
            raise LicenceBlock("LICENCE_LIMIT", f"the licence allows {lic.max_environments} environment(s); {n} already exist")


def check_connector(db: Session, org_id: str, cfg: LicenceConfig, ctype: str, what: str = "use this connector") -> None:
    lic = require_active(db, org_id, cfg, what)
    if lic and not lic.allows_connector(ctype):
        raise LicenceBlock("LICENCE_CONNECTOR", f"the licence does not include the '{ctype}' connector")


def check_email(db: Session, org_id: str, cfg: LicenceConfig, email: str) -> None:
    lic = require_active(db, org_id, cfg, "add a user")
    if lic and not lic.allows_email(email):
        raise LicenceBlock("LICENCE_DOMAIN", f"the licence covers only: {', '.join(lic.domains)}")


def flow_connector_types(db: Session, org_id: str, definition: dict) -> set[str]:
    codes = {str(n.get("config", {}).get("connection")) for n in definition.get("nodes", []) if n.get("config", {}).get("connection")}
    if not codes:
        return set()
    return set(db.scalars(select(m.Connection.connector_type).where(m.Connection.org_id == org_id, m.Connection.code.in_(codes))))


def check_start(db: Session, org_id: str, cfg: LicenceConfig, store, definition: dict) -> None:
    """Before an execution is queued: active licence, every connector entitled, and a free worker slot."""
    lic = require_active(db, org_id, cfg, "start an execution")
    if not lic:
        return
    for t in sorted(flow_connector_types(db, org_id, definition)):
        if not lic.allows_connector(t):
            raise LicenceBlock("LICENCE_CONNECTOR", f"this integration uses the '{t}' connector, which the licence does not include")
    used = store.count_slots(org_id)
    if used >= lic.worker_capacity:
        raise LicenceBlock("LICENCE_LIMIT", f"worker capacity reached: the licence allows {lic.worker_capacity} concurrent execution(s) and {used} are queued or running")


def check_capacity(db: Session, org_id: str, cfg: LicenceConfig, store) -> None:
    lic = require_active(db, org_id, cfg, "retry an execution")
    if lic and store.count_slots(org_id) >= lic.worker_capacity:
        raise LicenceBlock("LICENCE_LIMIT", f"worker capacity reached: the licence allows {lic.worker_capacity} concurrent execution(s)")


def install(db: Session, org_id: str, user_id: str, cfg: LicenceConfig, artifact: str) -> tuple[m.LicenceRecord, Snapshot]:
    """Verify, bind to this organisation, refuse older/duplicate licences, then append. Raises core.LicenceError."""
    lic = core.verify(artifact, list(cfg.public_keys))
    org = db.get(m.Organization, org_id)
    if org.code != lic.org_code:
        raise core.LicenceError("ORG_MISMATCH", "this licence was issued for a different organisation")
    if db.scalar(select(m.LicenceRecord.id).where(m.LicenceRecord.org_id == org_id, m.LicenceRecord.licence_id == lic.licence_id)):
        raise core.LicenceError("ALREADY_INSTALLED", "a licence with this id is already installed")
    cur = snapshot(db, org_id, cfg)
    if cur.record and cur.licence and lic.issued_at < cur.licence.issued_at:
        raise core.LicenceError("OLDER_LICENCE", "this licence was issued before the installed one; install the newer licence")
    if core.state(lic, core.utcnow()) == "EXPIRED":
        raise core.LicenceError("EXPIRED", "this licence has already expired")
    rec = m.LicenceRecord(org_id=org_id, licence_id=lic.licence_id, artifact=artifact.strip(), installed_by=user_id)
    db.add(rec)
    db.flush()
    return rec, snapshot(db, org_id, cfg)


def usage(db: Session, org_id: str, cfg: LicenceConfig, store, alive_workers: int | None) -> dict:
    snap = snapshot(db, org_id, cfg)
    lic = snap.licence
    envs = db.scalar(select(func.count()).select_from(m.Environment).where(m.Environment.org_id == org_id)) or 0
    conns = sorted(set(db.scalars(select(m.Connection.connector_type).where(m.Connection.org_id == org_id))) - {"remote"})
    emails = db.scalars(select(m.User.email).where(m.User.org_id == org_id, m.User.is_active.is_(True))).all()
    out = {"enforcement": cfg.enforce, "state": snap.state, "problem": snap.problem or None,
           "licence": lic.view() if lic else None,
           "installed_at": snap.record.installed_at if snap.record else None,
           "days_remaining": (lic.not_after - core.utcnow()).days if lic and snap.state in ACTIVE_STATES else None,
           "usage": {"environments": envs, "worker_slots": store.count_slots(org_id), "workers_alive": alive_workers,
                     "connector_types_in_use": conns,
                     "connectors_outside_licence": [c for c in conns if lic and not lic.allows_connector(c)],
                     "users_outside_domain": [e for e in emails if lic and not lic.allows_email(e)] if lic else []},
           "trusted_keys": len(cfg.public_keys)}
    return out

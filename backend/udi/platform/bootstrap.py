"""Seed permissions/roles and create the first organization + admin. Idempotent.
CLI: UDI_DATABASE_URL=... UDI_ADMIN_PASSWORD=... python -m udi.platform.bootstrap org-code "Org Name" admin@x.com"""
from __future__ import annotations

import os
import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

from udi.platform.models import (Environment, Organization, Permission, Role, RolePermission, User,
                                 UserRoleAssignment)
from udi.platform.security import hash_password

PERMISSIONS = {
    "user.manage": "Create users, assign roles", "env.manage": "Manage environments",
    "connection.read": "View connections", "connection.manage": "Create/edit connections and env configs",
    "flow.read": "View flows", "flow.design": "Create/edit draft flows", "flow.publish": "Publish flow versions",
    "flow.deploy": "Deploy versions to an environment", "flow.execute": "Run/retry executions",
    "execution.read": "View executions", "execution.view_payload": "See unmasked record payloads",
    "audit.read": "Read audit log", "data.preview": "Preview real source/target data while designing",
    "schedule.manage": "Create/edit schedules and API triggers for an environment",
    "notification.manage": "Configure notification channels and see delivery history",
    "agent.manage": "Enrol, view and revoke Secure Agents",
    "approval.decide": "Approve or reject deployment requests for an environment (never your own)",
    "licence.manage": "Install a licence and see its full usage and history",
    "sso.manage": "Configure single sign-on providers (OpenID Connect / SAML)",
    "file.read": "List uploaded files and see their metadata and detected schema",
    "file.upload": "Upload data files into an environment",
    "file.download": "Download the contents of uploaded files",
    "file.delete": "Delete uploaded files and change how they are read",
}
ROLES = {
    "Administrator": list(PERMISSIONS),
    "Designer": ["connection.read", "flow.read", "flow.design", "flow.publish", "flow.deploy", "execution.read",
                 "data.preview", "file.read", "file.upload"],
    "Operator": ["connection.read", "flow.read", "flow.execute", "execution.read", "execution.view_payload",
                 "schedule.manage", "file.read", "file.upload", "file.download"],
    "Approver": ["connection.read", "flow.read", "execution.read", "approval.decide"],
    "Viewer": ["connection.read", "flow.read", "execution.read", "file.read"],
}


def seed_rbac(db: Session) -> None:
    for code, desc in PERMISSIONS.items():
        if not db.get(Permission, code):
            db.add(Permission(code=code, description=desc))
    db.flush()
    for name, perms in ROLES.items():
        role = db.scalar(select(Role).where(Role.name == name))
        if not role:
            role = Role(name=name)
            db.add(role)
            db.flush()
        have = {p.permission_code for p in role.permissions}
        for p in perms:
            if p not in have:
                db.add(RolePermission(role_id=role.id, permission_code=p))
    db.flush()


def bootstrap(db: Session, org_code: str, org_name: str, admin_email: str, admin_password: str) -> User:
    seed_rbac(db)
    org = db.scalar(select(Organization).where(Organization.code == org_code))
    if not org:
        org = Organization(code=org_code, name=org_name)
        db.add(org)
        db.flush()
        for code in ("DEV", "TEST", "PROD"):
            db.add(Environment(org_id=org.id, code=code, name=code))
    user = db.scalar(select(User).where(User.email == admin_email))
    if not user:
        from udi.platform.passwords import problems
        bad = problems(admin_password, admin_email)
        if bad:
            raise ValueError("admin password " + "; ".join(bad))
        user = User(org_id=org.id, email=admin_email, display_name="Administrator",
                    password_hash=hash_password(admin_password))
        db.add(user)
        db.flush()
        role = db.scalar(select(Role).where(Role.name == "Administrator"))
        db.add(UserRoleAssignment(user_id=user.id, role_id=role.id, environment_id=None))
    db.commit()
    return user


if __name__ == "__main__":
    from sqlalchemy import create_engine
    eng = create_engine(os.environ["UDI_DATABASE_URL"])
    if sys.argv[1:] == ["--seed-only"]:  # upgrades: grant newly added permissions to the built-in roles; needs no organisation or administrator details
        with Session(eng) as s:
            seed_rbac(s)
            s.commit()
        print("roles and permissions seeded")
        sys.exit(0)
    org_code, org_name, email = sys.argv[1:4]
    with Session(eng) as s:
        bootstrap(s, org_code, org_name, email, os.environ.get("UDI_ADMIN_PASSWORD", ""))  # only used when the admin does not exist yet: remove it from the environment after the first run
    print("bootstrapped", org_code)

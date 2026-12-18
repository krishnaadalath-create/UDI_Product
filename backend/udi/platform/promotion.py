"""Environment promotion: the ordered path, the ACTIVE version per environment, history, comparison and a read-only
readiness check ("preflight") that the promote action enforces.

Definitions (decisions #62-65):
  * path       an ordered list of environment codes per organisation (default DEV, TEST, PROD). A version may only enter a stage after
               it was deployed to the stage before it. Environments outside the path have no ordering rule.
  * active     the NEWEST deployment record of a flow in an environment. A rollback is therefore just a newer record of an older version.
  * promote    deploy an exact, immutable, published version to the next stage with every blocker checked first. It never edits a
               connection's configuration: connections are configured per environment, by people with that permission, not by a deployment."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from udi.platform import approvals as appr
from udi.platform import licence as lic
from udi.platform import models as m

DEFAULT_STAGES = ["DEV", "TEST", "PROD"]


def get_path(db: Session, org_id: str) -> dict:
    row = db.get(m.PromotionPath, org_id)
    existing = {e.code for e in db.scalars(select(m.Environment).where(m.Environment.org_id == org_id))}
    if row:
        return {"stages": [s for s in row.stages if s in existing], "require_successful_run": row.require_successful_run, "configured": True}
    return {"stages": [s for s in DEFAULT_STAGES if s in existing], "require_successful_run": False, "configured": False}


def predecessor(stages: list[str], env_code: str) -> str | None:
    return stages[stages.index(env_code) - 1] if env_code in stages and stages.index(env_code) > 0 else None


def active(db: Session, flow_id: str, env_id: str) -> tuple[m.FlowDeployment, m.FlowVersion] | None:
    """The newest deployment of this flow in this environment (any status of version: a retired one is still what was last deployed)."""
    row = db.execute(select(m.FlowDeployment, m.FlowVersion).join(m.FlowVersion, m.FlowVersion.id == m.FlowDeployment.flow_version_id)
                     .where(m.FlowVersion.flow_id == flow_id, m.FlowDeployment.environment_id == env_id)
                     .order_by(m.FlowDeployment.deployed_at.desc(), m.FlowVersion.version.desc())).first()
    return (row[0], row[1]) if row else None


def deployed_ever(db: Session, version_id: str, env_id: str) -> bool:
    return bool(db.scalar(select(m.FlowDeployment.id).where(m.FlowDeployment.flow_version_id == version_id, m.FlowDeployment.environment_id == env_id)))


def is_rollback(db: Session, version: m.FlowVersion, env_id: str) -> bool:
    cur = active(db, version.flow_id, env_id)
    return bool(cur and cur[1].version > version.version)


def connection_codes(defn: dict) -> list[str]:
    return sorted({str(n.get("config", {}).get("connection")) for n in defn.get("nodes", []) if n.get("config", {}).get("connection")})


def _short(v, n=160):
    t = repr(v) if not isinstance(v, str) else v
    return t if len(t) <= n else t[:n] + "…"


def diff_detail(old: dict | None, new: dict) -> dict:
    """Node-level comparison with WHICH configuration keys changed (values shortened; flows hold no secrets by construction)."""
    idx = lambda d: {n.get("id"): n for n in (d or {}).get("nodes", []) if isinstance(n, dict)}
    a, b = idx(old), idx(new)
    changed = []
    for k in sorted(set(a) & set(b)):
        if a[k] == b[k]:
            continue
        ca, cb = a[k].get("config", {}), b[k].get("config", {})
        keys = sorted(x for x in set(ca) | set(cb) if ca.get(x) != cb.get(x))
        changed.append({"node": k, "type": b[k].get("type"), "type_changed": a[k].get("type") != b[k].get("type"),
                        "config": [{"key": x, "from": _short(ca.get(x)), "to": _short(cb.get(x))} for x in keys]})
    ed = lambda d: {(e.get("source"), e.get("target"), e.get("source_port"), e.get("target_port")) for e in (d or {}).get("edges", [])}
    ea, eb = ed(old), ed(new)
    fmt = lambda t: {"source": t[0], "target": t[1]}
    settings = [{"key": k, "from": _short((old or {}).get(k)), "to": _short(new.get(k))} for k in ("chunk_size", "fail_fast") if (old or {}).get(k) != new.get(k)]
    return {"baseline": old is not None, "added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)), "changed": changed,
            "edges_added": [fmt(t) for t in sorted(eb - ea, key=str)], "edges_removed": [fmt(t) for t in sorted(ea - eb, key=str)],
            "settings": settings, "identical": old is not None and old == new}


def _chk(key: str, status: str, title: str, message: str, **extra) -> dict:
    return {"key": key, "status": status, "title": title, "message": message, **extra}


def preflight(db: Session, *, org_id: str, flow: m.Flow, version: m.FlowVersion, env: m.Environment, licence: lic.LicenceConfig, store) -> dict:
    """Everything that would stop (fail) or deserve a look (warn) before `version` goes to `env`. Read-only."""
    path = get_path(db, org_id)
    stages = path["stages"]
    pre_code = predecessor(stages, env.code)
    pre_env = db.scalar(select(m.Environment).where(m.Environment.org_id == org_id, m.Environment.code == pre_code)) if pre_code else None
    cur = active(db, flow.id, env.id)
    rollback = bool(cur and cur[1].version > version.version)
    checks: list[dict] = []

    if version.status == "PUBLISHED":
        checks.append(_chk("published", "pass", "Published version", f"v{version.version} is published and immutable (fingerprint {version.checksum[:12]})."))
    else:
        checks.append(_chk("published", "fail", "Published version", f"v{version.version} is {version.status}; only published versions can be promoted."))

    if cur and cur[1].id == version.id:
        checks.append(_chk("active", "fail", "Not already active", f"v{version.version} is already the active version in {env.code}."))
    elif rollback:
        checks.append(_chk("active", "warn", "Rollback", f"This replaces v{cur[1].version} with the OLDER v{version.version} in {env.code}. A note explaining why is required."))
    else:
        checks.append(_chk("active", "pass", "Not already active", f"{env.code} currently runs " + (f"v{cur[1].version}." if cur else "nothing from this integration.")))

    if env.code not in stages:
        checks.append(_chk("order", "info", "Promotion order", f"{env.code} is not part of the promotion path, so no ordering rule applies."))
    elif not pre_env:
        checks.append(_chk("order", "pass", "Promotion order", f"{env.code} is the first stage."))
    elif deployed_ever(db, version.id, pre_env.id):
        checks.append(_chk("order", "pass", "Promotion order", f"v{version.version} was deployed to {pre_code}, the stage before {env.code}."))
    else:
        checks.append(_chk("order", "fail", "Promotion order", f"v{version.version} must be deployed to {pre_code} first."))

    if pre_env:
        ok = store.has_success(org_id, flow.code, version.version, pre_code)
        if ok:
            checks.append(_chk("tested", "pass", "Proven in the previous stage", f"v{version.version} ran successfully in {pre_code}."))
        elif path["require_successful_run"]:
            checks.append(_chk("tested", "fail", "Proven in the previous stage", f"The promotion path requires a successful run of v{version.version} in {pre_code} first."))
        else:
            checks.append(_chk("tested", "warn", "Proven in the previous stage", f"v{version.version} has never run successfully in {pre_code}."))

    # connections must be configured for THIS environment; nothing here changes them
    conn_msgs: list[tuple[str, str, str]] = []
    for code in connection_codes(version.definition):
        c = db.scalar(select(m.Connection).where(m.Connection.org_id == org_id, m.Connection.code == code))
        if not c:
            conn_msgs.append(("fail", code, "is not defined"))
            continue
        cfg = db.scalar(select(m.ConnectionEnvConfig).where(m.ConnectionEnvConfig.connection_id == c.id, m.ConnectionEnvConfig.environment_id == env.id))
        if not cfg:
            conn_msgs.append(("fail", code, f"is not configured for {env.code}"))
            continue
        if cfg.status == "FAILED":
            conn_msgs.append(("warn", code, f"failed its last test in {env.code}"))
        elif cfg.status != "HEALTHY":
            conn_msgs.append(("warn", code, f"has not been tested in {env.code}"))
        if pre_env:
            pcfg = db.scalar(select(m.ConnectionEnvConfig).where(m.ConnectionEnvConfig.connection_id == c.id, m.ConnectionEnvConfig.environment_id == pre_env.id))
            if pcfg and cfg.settings and cfg.settings == pcfg.settings and cfg.agent_id == pcfg.agent_id:
                conn_msgs.append(("warn", code, f"uses exactly the same endpoint settings in {env.code} as in {pre_code} - is it really pointing at {env.code}'s own system?"))
    if not connection_codes(version.definition):
        checks.append(_chk("connections", "info", "Connections", "This integration uses no connections."))
    elif not conn_msgs:
        checks.append(_chk("connections", "pass", "Connections", f"Every connection is configured for {env.code}."))
    else:
        st = "fail" if any(s == "fail" for s, _, _ in conn_msgs) else "warn"
        checks.append(_chk("connections", st, "Connections", "; ".join(f"'{c}' {t}" for _, c, t in conn_msgs) + ".", items=[{"connection": c, "status": s, "message": t} for s, c, t in conn_msgs]))

    try:
        l = lic.require_active(db, org_id, licence, "deploy")
        types = set(lic.flow_connector_types(db, org_id, version.definition))
        bad = sorted(t for t in types if l and not l.allows_connector(t))
        checks.append(_chk("licence", "fail", "Licence", "The licence does not include: " + ", ".join(bad) + ".") if bad else _chk("licence", "pass", "Licence", "Licence allows this integration." if l else "Licence enforcement is off."))
    except lic.LicenceBlock as e:
        checks.append(_chk("licence", "fail", "Licence", e.message))

    pol = appr.policy_for(db, org_id, env.id)
    if not pol:
        checks.append(_chk("approval", "pass", "Approval", f"{env.code} needs no approval."))
    else:
        r = appr.live_request(db, version.id, env.id)
        if r and r.status == "APPROVED":
            checks.append(_chk("approval", "pass", "Approval", "An approval for exactly this version is ready to use.", request_id=r.id))
        elif r:
            checks.append(_chk("approval", "fail", "Approval", f"Waiting for approval ({r.status.lower()}).", request_id=r.id))
        else:
            checks.append(_chk("approval", "fail", "Approval", f"{env.code} requires {pol.required_approvals} approval(s): request them first."))

    changes = diff_detail(cur[1].definition if cur else None, version.definition)
    return {"flow": flow.code, "version": version.version, "environment": env.code, "previous_stage": pre_code, "rollback": rollback,
            "active_version": cur[1].version if cur else None, "checks": checks, "changes": changes,
            "can_promote": not any(c["status"] == "fail" for c in checks), "blockers": [c["key"] for c in checks if c["status"] == "fail"]}

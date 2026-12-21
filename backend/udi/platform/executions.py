"""The ONE place that starts / retries executions. Used by the API (manual run), the scheduler and API triggers, so
version resolution, deployment checks and overlap prevention cannot diverge between entry points."""
from __future__ import annotations

from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from udi.engine.executor import Executor, FlowInvalid
from udi.engine.graph import Flow as FlowDef
from udi.engine.store import Store
from udi.platform import models as m
from udi.platform import agent_exec
from udi.platform import licence as lic
from udi.platform.registry import build_registry
from udi.platform.security import SecretsProvider

TERMINAL = ("SUCCEEDED", "FAILED", "PARTIAL_SUCCESS", "CANCELLED")


class StartError(Exception):
    """Business-rule refusal. `code` is stable and machine-readable (ALREADY_RUNNING, NOT_DEPLOYED, ...)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def resolve_version(db: Session, flow: m.Flow, env: m.Environment, pinned: int | None) -> m.FlowVersion:
    """Pinned version, or the ACTIVE (most recently deployed) PUBLISHED version in `env`. Must be deployed there."""
    q = (select(m.FlowVersion).join(m.FlowDeployment, m.FlowDeployment.flow_version_id == m.FlowVersion.id)
         .where(m.FlowVersion.flow_id == flow.id, m.FlowVersion.status == "PUBLISHED",
                m.FlowDeployment.environment_id == env.id))
    if pinned is not None:
        q = q.where(m.FlowVersion.version == pinned)
    # The ACTIVE version is the newest deployment record, not the highest version number: that is what makes a rollback real.
    v = db.scalars(q.order_by(m.FlowDeployment.deployed_at.desc(), m.FlowVersion.version.desc())).first()
    if not v:
        what = f"version {pinned}" if pinned is not None else "any published version"
        raise StartError("NOT_DEPLOYED", f"{what} of '{flow.code}' is not deployed to {env.code}")
    return v


def start_execution(db: Session, *, store: Store, secrets: SecretsProvider, enqueue: Callable[[str], None],
                    org_id: str, flow: m.Flow, env: m.Environment, version: int | None = None,
                    licence: lic.LicenceConfig, actor_id: str | None = None, source: str = "manual", source_ref: str | None = None) -> str:
    v = resolve_version(db, flow, env, version)
    try:  # licence: active, connectors entitled, worker slot free (a no-op when enforcement is off)
        lic.check_start(db, org_id, licence, store, v.definition)
    except lic.LicenceBlock as e:
        raise StartError(e.code, e.message) from e
    busy = store.active_run(org_id, flow.code, env.code)
    if busy:  # overlap prevention: one active execution per flow per environment
        raise StartError("ALREADY_RUNNING", f"execution {busy} of this flow is still active in {env.code}")
    agent_id = agent_exec.agent_for(env)
    if agent_id:  # this environment runs executions entirely on a Secure Agent: fail fast, with a clear reason, before a run row exists
        from udi.agent.gateway import get_gateway
        from udi.sdk import ConnectorError
        try:
            agent_exec.plan(db, org_id, env, v.definition, agent_id)
            agent_exec.ensure_capable(get_gateway().check_agent(agent_id, org_id))
        except agent_exec.AgentExecError as e:
            raise StartError(e.code, e.message) from e
        except ConnectorError as e:
            raise StartError(e.code, str(e)) from e
    fdef = FlowDef.model_validate({**v.definition, "code": flow.code}).model_copy(update={"version": v.version})
    reg = build_registry(db, org_id, env, secrets, False)  # validation needs capabilities only
    try:
        run_id = Executor(reg, store).prepare(fdef, environment_code=env.code, flow_version_id=v.id,
                                              triggered_by=actor_id or f"{source}:{source_ref or ''}", org_id=org_id, agent_id=agent_id)
    except FlowInvalid as e:
        raise StartError("FLOW_INVALID", str(e)) from e
    db.add(m.AuditEvent(org_id=org_id, actor_id=actor_id, action="execution.start", entity_type="execution",
                        entity_id=run_id, environment_code=env.code,
                        detail={"flow": flow.code, "version": v.version, "source": source, "source_ref": source_ref}))
    db.commit()  # release the read transaction, then hand over to the queue
    enqueue(run_id)
    return run_id


def retry_run(store: Store, enqueue_targets: Callable[[str, list[str]], None], *, org_id: str, run_id: str,
              env_code: str, targets: list[str] | None = None, check: Callable[[], None] | None = None) -> list[str]:
    """Re-run unfinished targets of a finished run from their checkpoints. Returns the targets queued."""
    run = store.run_info(run_id)
    if not run or run["status"] not in TERMINAL:
        raise StartError("NOT_TERMINAL", f"execution is {run['status'] if run else 'unknown'}; retry applies to finished executions")
    if store.active_run(org_id, run["flow_code"], env_code):
        raise StartError("ALREADY_RUNNING", "another execution of this flow is active in this environment")
    st = store.target_status(run_id)
    unknown = [t for t in (targets or []) if t not in st]
    if unknown:
        raise StartError("UNKNOWN_TARGET", f"unknown targets {unknown}")
    todo = [t for t, v in st.items() if v["status"] != "SUCCEEDED" and (not targets or t in targets)]
    if not todo:
        raise StartError("NOTHING_TO_RETRY", "all selected targets already succeeded")
    if check:
        check()  # e.g. licence worker capacity; raises StartError
    store.set_control(run_id, None)
    store.set_run_status(run_id, "QUEUED")
    enqueue_targets(run_id, todo)
    return todo

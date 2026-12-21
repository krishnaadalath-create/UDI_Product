"""How the `managed_files` connector finds files: a process-wide handle on the database, set by the API and by workers (the processes that run
engines on the control plane). An agent has no such handle on purpose: uploaded files live in UDI, so they cannot be read by an agent-run."""
from __future__ import annotations

from sqlalchemy import Engine
from sqlalchemy.orm import Session

_engine: Engine | None = None


def configure(engine: Engine | None) -> None:
    global _engine
    _engine = engine


def engine() -> Engine | None:
    return _engine


def session() -> Session:
    if _engine is None:
        raise RuntimeError("managed files are not available in this process")
    return Session(_engine)

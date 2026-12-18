import os
from alembic import context
from sqlalchemy import create_engine

from udi.engine.store import md as exec_md
from udi.jobs import jobs_md
from udi.platform.secrets_store import secrets_md
from udi.platform.models import Base

target_metadata = [Base.metadata, exec_md, jobs_md, secrets_md]


def _url() -> str:
    url = os.environ.get("UDI_DATABASE_URL") or context.config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("Set UDI_DATABASE_URL")
    return url


def run_migrations_online() -> None:
    engine = create_engine(_url())
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=target_metadata, render_as_batch=True)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()

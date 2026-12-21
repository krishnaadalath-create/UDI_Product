"""Engine factory. SQLite (dev only) gets WAL + a busy timeout so API and worker processes can share a file."""
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine


def make_engine(url: str) -> Engine:
    """Pool size is tunable (UDI_DB_POOL_SIZE / UDI_DB_MAX_OVERFLOW / UDI_DB_POOL_TIMEOUT): the SQLAlchemy defaults (5 + 10, wait 30 s) are exhausted by a few dozen
    concurrent requests, which then queue for 30 s and fail. Pool arguments do not apply to in-memory SQLite."""
    import os
    kw: dict = {}
    if url != "sqlite://" and ":memory:" not in url:
        for env, arg in (("UDI_DB_POOL_SIZE", "pool_size"), ("UDI_DB_MAX_OVERFLOW", "max_overflow"), ("UDI_DB_POOL_TIMEOUT", "pool_timeout")):
            if os.environ.get(env):
                kw[arg] = int(os.environ[env])
    engine = create_engine(url, future=True, **kw)
    if engine.dialect.name == "sqlite" and ":memory:" not in url and url != "sqlite://":
        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()
    return engine

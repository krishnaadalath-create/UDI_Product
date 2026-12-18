"""Generic SQL database connector (SQLAlchemy). Table identifiers are resolved by reflection - never
interpolated into SQL - so object names cannot inject. Writes insert the rows AND an idempotency-ledger
row in ONE transaction, so a write is atomically applied-or-not and reconcile() is exact.

settings: url (secret-free, e.g. 'postgresql+psycopg://host/db'), username, password (injected from the
secrets manager by the resolver, never persisted in flow definitions)."""
from typing import Iterator

from sqlalchemy import Column, MetaData, String, Table, create_engine, insert, select
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError, NoSuchTableError, OperationalError

from udi.sdk import (Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema,
                     RecordBatch, WriteResult)

LEDGER = "udi_write_ledger"


class DatabaseConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        s = config.settings
        url = make_url(s["url"])
        if s.get("username"):
            url = url.set(username=s["username"])
        if s.get("password"):
            url = url.set(password=s["password"])
        self.engine = create_engine(url, future=True, pool_pre_ping=True)
        self._meta = MetaData()
        self.ledger = Table(LEDGER, self._meta, Column("idem_key", String(300), primary_key=True),
                            Column("object_name", String(200), primary_key=True))

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="database", can_read=True, can_write=True, schema_discovery=True,
                            pagination=True, bulk=True, transactions=True, idempotency=True,
                            auth_methods=["basic"], secure_agent_compatible=True)

    def validate_config(self, config):
        return [] if config.settings.get("url") else ["url is required"]

    def test_connection(self) -> None:
        try:
            with self.engine.connect() as c:
                c.exec_driver_sql("SELECT 1")
        except (OperationalError, DBAPIError) as e:
            raise ConnectorError(f"connection failed: {type(e.orig).__name__}", "CONNECT_FAILED", True) from e

    def _table(self, name: str) -> Table:
        try:
            return Table(name, MetaData(), autoload_with=self.engine)
        except NoSuchTableError as e:
            raise ConnectorError(f"table '{name}' not found", "NOT_FOUND") from e

    def discover_schema(self, object_name, options=None):
        t = self._table(object_name)
        return ObjectSchema(name=object_name, fields=[
            FieldSchema(name=c.name, type=str(c.type).lower(), nullable=bool(c.nullable)) for c in t.columns])

    def read(self, object_name, *, batch_size, cursor=None, options=None) -> Iterator[RecordBatch]:
        t = self._table(object_name)
        q = select(t)
        if t.primary_key.columns:  # deterministic order so resume-by-skip is correct
            q = q.order_by(*t.primary_key.columns)
        skip, pos = int(cursor or 0), 0
        buf: list[dict] = []
        with self.engine.connect() as c:
            for row in c.execution_options(stream_results=True).execute(q):
                pos += 1
                if pos <= skip:
                    continue
                buf.append(dict(row._mapping))
                if len(buf) >= batch_size:
                    yield RecordBatch(records=buf, next_cursor=str(pos))
                    buf = []
        if buf:
            yield RecordBatch(records=buf)

    def prepare_write(self, object_name: str) -> None:
        self._table(object_name)  # fail early if the target table is missing
        self._ensure_ledger()

    def _ensure_ledger(self) -> None:
        self.ledger.create(self.engine, checkfirst=True)

    def reconcile(self, object_name, idempotency_key):
        self._ensure_ledger()
        with self.engine.connect() as c:
            hit = c.execute(select(self.ledger.c.idem_key).where(
                (self.ledger.c.idem_key == idempotency_key) & (self.ledger.c.object_name == object_name))).first()
        return hit is not None  # atomic ledger: absent means definitively not applied

    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        t = self._table(object_name)
        self._ensure_ledger()
        cols = {c.name for c in t.columns}
        rows = [{k: v for k, v in r.items() if k in cols} for r in records]
        try:
            with self.engine.begin() as c:
                if c.execute(select(self.ledger.c.idem_key).where(
                        (self.ledger.c.idem_key == idempotency_key) &
                        (self.ledger.c.object_name == object_name))).first():
                    return WriteResult(written=0, skipped_duplicate=True)
                if rows:
                    c.execute(insert(t), rows)
                c.execute(insert(self.ledger).values(idem_key=idempotency_key, object_name=object_name))
        except OperationalError as e:
            raise ConnectorError(f"write failed: {type(e.orig).__name__}", "WRITE_FAILED", True) from e
        except DBAPIError as e:
            raise ConnectorError(f"write rejected: {type(e.orig).__name__}: {e.orig}", "WRITE_REJECTED") from e
        return WriteResult(written=len(rows))

    def close(self) -> None:
        self.engine.dispose()

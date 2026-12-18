"""RemoteConnector: a connection bound to a Secure Agent. To the engine it is an ordinary connector; every operation is
sent to the agent, which runs the REAL connector inside the customer network. Credentials never reach the control plane:
the connection stores only secret NAMES, which the agent resolves from its local store."""
from __future__ import annotations

from typing import Iterator, Optional

from udi.agent import protocol as P
from udi.agent.gateway import get_gateway
from udi.sdk import (Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema, RecordBatch, WriteResult)

OP_TIMEOUTS = {"test_connection": 60.0, "discover_schema": 120.0, "read_batch": 180.0, "write": 300.0, "reconcile": 60.0, "prepare_write": 60.0,
               "finalize_write": 1800.0, "read_close": 30.0}


class RemoteConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        s = config.settings
        self.agent_id, self.org_id, self.ctype = s["_agent_id"], s.get("_org_id", ""), s["_real_type"]
        self.settings, self.refs = dict(s.get("_settings") or {}), dict(s.get("_secret_refs") or {})
        self._dest = self._destination_label()

    @classmethod
    def capabilities(cls) -> Capabilities:  # pragma: no cover - the registry reports the REAL connector's capabilities
        return Capabilities(connector_type="remote", can_read=True, can_write=True)

    def _destination_label(self) -> str:
        from urllib.parse import urlsplit
        s = self.settings
        for k in ("base_url", "endpoint_url", "url"):
            if s.get(k):
                return (urlsplit(str(s[k])).hostname or "")[:100] if "://" in str(s[k]) else ""
        return str(s.get("host") or s.get("base_dir", ""))[:100]

    def _call(self, op: str, **args):
        return get_gateway().call(self.agent_id, self.org_id, op, self.ctype, self.settings, self.refs, args, timeout=OP_TIMEOUTS.get(op, 120.0), destination=self._dest)

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        return []  # secrets are not visible here; the agent validates when it runs the operation

    def test_connection(self) -> None:
        self._call("test_connection")

    def discover_schema(self, object_name, options=None) -> ObjectSchema:
        r = self._call("discover_schema", object=object_name, options=options or {})
        return ObjectSchema(name=r["name"], fields=[FieldSchema(**f) for f in r["fields"]])

    def read(self, object_name, *, batch_size, cursor=None, options=None) -> Iterator[RecordBatch]:
        session, done = None, False
        try:
            while True:
                r = self._call("read_batch", object=object_name, batch_size=batch_size, cursor=cursor if session is None else None,
                               options=options or {}, session=session)
                session, done = r["session"], bool(r["done"])
                recs = P.decode_records(r["records"])
                if recs:
                    yield RecordBatch(records=recs, next_cursor=r.get("next_cursor"))
                if done:
                    return
        finally:
            if session and not done:  # consumer stopped early (preview, error): release the agent-side generator
                try:
                    self._call("read_close", session=session)
                except ConnectorError:
                    pass

    def prepare_write(self, object_name: str) -> None:
        self._call("prepare_write", object=object_name)

    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        r = self._call("write", object=object_name, records=P.encode_records(records), idempotency_key=idempotency_key, options=options or {})
        return WriteResult(**r)

    def reconcile(self, object_name: str, idempotency_key: str) -> Optional[bool]:
        return self._call("reconcile", object=object_name, idempotency_key=idempotency_key)["value"]

    def finalize_write(self, object_name: str, *, options: dict | None = None) -> None:
        self._call("finalize_write", object=object_name, options=options or {})

"""Connector SDK: typed models and the connector interface."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Iterator, Optional

from pydantic import BaseModel, Field

Record = dict[str, Any]


class ConnectorError(Exception):
    """Standard connector error. `retryable` tells the engine whether a retry may help."""

    def __init__(self, message: str, code: str = "CONNECTOR_ERROR", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class Capabilities(BaseModel):
    """Declared by every connector; the engine never assumes a capability."""

    connector_type: str
    version: str = "1.0.0"
    can_read: bool = False
    can_write: bool = False
    schema_discovery: bool = False
    pagination: bool = False
    bulk: bool = False
    upsert: bool = False
    transactions: bool = False
    idempotency: bool = False  # supports reconcile(idempotency_key)
    async_jobs: bool = False
    auth_methods: list[str] = Field(default_factory=list)
    secure_agent_compatible: bool = False
    keyed_lookup: bool = False  # can answer "rows whose key is one of these" (reference data for lookups and exists-rules) without reading everything
    max_batch_size: Optional[int] = None


class FieldSchema(BaseModel):
    name: str
    type: str = "string"
    nullable: bool = True


class ObjectSchema(BaseModel):
    name: str
    fields: list[FieldSchema]


class RecordBatch(BaseModel):
    records: list[Record]
    next_cursor: Optional[str] = None  # opaque; None when exhausted


class WriteResult(BaseModel):
    written: int
    skipped_duplicate: bool = False  # True when idempotency key was already applied
    external_ids: list[str] = Field(default_factory=list)
    # records the TARGET refused (bad type, too long, constraint): {"index": position in the chunk, "field", "code", "message"}. The rest were written.
    rejected: list[dict] = Field(default_factory=list)


class ConnectionConfig(BaseModel):
    """Resolved (non-secret) config. Secrets are injected by a secrets manager, never stored in flows."""

    connector_type: str
    settings: dict[str, Any] = Field(default_factory=dict)


class Connector(ABC):
    @classmethod
    @abstractmethod
    def capabilities(cls) -> Capabilities: ...

    @abstractmethod
    def validate_config(self, config: ConnectionConfig) -> list[str]:
        """Return a list of problems (empty if valid)."""

    @abstractmethod
    def test_connection(self) -> None:
        """Raise ConnectorError on failure."""

    def discover_schema(self, object_name: str, options: dict | None = None) -> ObjectSchema:
        raise ConnectorError("schema discovery not supported", "UNSUPPORTED")

    def read(self, object_name: str, *, batch_size: int, cursor: str | None = None,
             options: dict | None = None) -> Iterator[RecordBatch]:
        raise ConnectorError("read not supported", "UNSUPPORTED")

    def write(self, object_name: str, records: list[Record], *, idempotency_key: str,
              options: dict | None = None) -> WriteResult:
        raise ConnectorError("write not supported", "UNSUPPORTED")

    def prepare_write(self, object_name: str) -> None:
        """Called once before streaming starts so sinks can do DDL/setup outside any open read cursor."""

    def finalize_write(self, object_name: str, *, options: dict | None = None) -> None:
        """Called once, after EVERY chunk of a target has been written and checkpointed (never on pause/cancel/failure).
        Must be idempotent: a resumed run calls it again. Used e.g. to atomically publish a file written as `.part`."""

    def reconcile(self, object_name: str, idempotency_key: str) -> Optional[bool]:
        """True=applied, False=not applied (safe to retry), None=cannot tell."""
        return None

    def get_metadata(self) -> dict:
        return self.capabilities().model_dump()

    def close(self) -> None:
        pass


class ConnectorRegistry:
    """Maps connector types to classes, and logical connection names to configs."""

    def __init__(self) -> None:
        self._types: dict[str, type[Connector]] = {}
        self._connections: dict[str, ConnectionConfig] = {}

    def register_type(self, name: str, cls: type[Connector]) -> None:
        self._types[name] = cls

    def register_connection(self, name: str, config: ConnectionConfig) -> None:
        self._connections[name] = config

    def capabilities_for(self, connection: str) -> Capabilities:
        cfg = self._connections[connection]
        real = cfg.settings.get("_real_type")  # a connection bound to a Secure Agent has the REAL connector's capabilities
        return self._types[real or cfg.connector_type].capabilities()

    def has_connection(self, name: str) -> bool:
        return name in self._connections

    def open(self, connection: str) -> Connector:
        cfg = self._connections[connection]
        inst = self._types[cfg.connector_type](cfg)  # type: ignore[call-arg]
        problems = inst.validate_config(cfg)
        if problems:
            raise ConnectorError(f"invalid config for {connection}: {problems}", "INVALID_CONFIG")
        return inst

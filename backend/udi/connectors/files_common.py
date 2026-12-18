"""Shared helpers for local-directory file connectors."""
from pathlib import Path

from udi.sdk import ConnectionConfig, ConnectorError, FieldSchema, ObjectSchema


def resolve(base: Path, name: str) -> Path:
    p = (base / name).resolve()
    if base != p and base not in p.parents:
        raise ConnectorError("path escapes base_dir", "FORBIDDEN")
    return p


def resolve_existing(base: Path, name: str) -> Path:
    p = resolve(base, name)
    if not p.is_file():
        raise ConnectorError(f"file not found: {name}", "NOT_FOUND")
    return p


def validate_base(config: ConnectionConfig) -> list[str]:
    return [] if config.settings.get("base_dir") else ["base_dir is required"]


def infer(values: list) -> str:
    vals = [v for v in values if v not in ("", None)]
    if not vals:
        return "string"
    if all(isinstance(v, bool) for v in vals):
        return "boolean"
    for typ, fn in (("integer", int), ("number", float)):
        try:
            for v in vals:
                if isinstance(v, bool):
                    raise ValueError
                fn(v)
            return typ
        except (ValueError, TypeError):
            continue
    return "string"


def schema_from_rows(name: str, columns: list[str], rows: list[dict]) -> ObjectSchema:
    if len(set(columns)) != len(columns):
        raise ConnectorError("duplicate headers", "DUPLICATE_HEADER")
    return ObjectSchema(name=name, fields=[FieldSchema(name=c, type=infer([r.get(c) for r in rows]))
                                           for c in columns])

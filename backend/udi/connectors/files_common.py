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


MAX_LIST_DEPTH = 3


def list_files(base: Path, extensions: tuple[str, ...], kind: str | None, search: str, limit: int) -> list[dict]:
    """Files under a connection's base_dir for the designer's drop-down: relative names (forward slashes), only the connector's own extensions, at most
    MAX_LIST_DEPTH folders deep. Hidden files and folders (leading '.'), such as the ledgers and parts the connectors keep beside their files, are left out.
    Shaped like the database connector's objects (name / schema / kind) so one endpoint and one drop-down serve both."""
    if kind not in (None, "", "file"):
        return []
    base = base.resolve()
    if not base.is_dir():
        raise ConnectorError(f"base_dir not found: {base}", "NOT_FOUND")
    needle, out = search.strip().lower(), []

    def walk(d: Path, depth: int) -> None:
        try:
            entries = sorted(d.iterdir(), key=lambda e: e.name.lower())
        except OSError:
            return
        for e in entries:
            if e.name.startswith(".") or e.is_symlink():
                continue
            if e.is_dir():
                if depth < MAX_LIST_DEPTH:
                    walk(e, depth + 1)
            elif e.suffix.lower() in extensions:
                rel = e.relative_to(base).as_posix()
                if not needle or needle in rel.lower():
                    out.append({"name": rel, "schema": None, "kind": "file"})
            if len(out) >= limit:
                return

    walk(base, 0)
    return out[:limit]

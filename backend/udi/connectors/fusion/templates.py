"""Immutable, versioned FBDI/HDL template storage (in the artifact store, scoped per organisation).

A template version can be created but never modified or deleted: a published flow references an explicit
(code, version), so what it produces cannot change underneath it. New content = a new version."""
from __future__ import annotations

import json

from udi.artifacts import ArtifactError, get_store
from udi.connectors.fusion.files import TemplateError, validate_template


def _path(org: str, kind: str, code: str, version: int) -> str:
    return f"templates/{org}/{kind}/{code}/v{int(version)}.json"


def list_versions(org: str, kind: str, code: str) -> list[int]:
    out = []
    for a in get_store().list(f"templates/{org}/{kind}/{code}"):
        name = a.path.rsplit("/", 1)[-1]
        if name.startswith("v") and name.endswith(".json") and name[1:-5].isdigit():
            out.append(int(name[1:-5]))
    return sorted(out)


def list_templates(org: str) -> list[dict]:
    seen: dict[tuple[str, str], list[int]] = {}
    for a in get_store().list(f"templates/{org}"):
        parts = a.path.split("/")  # templates/org/kind/code/vN.json
        if len(parts) == 5 and parts[4].startswith("v") and parts[4][1:-5].isdigit():
            seen.setdefault((parts[2], parts[3]), []).append(int(parts[4][1:-5]))
    return [{"kind": k, "code": c, "versions": sorted(v)} for (k, c), v in sorted(seen.items())]


def create_version(org: str, definition: dict) -> dict:
    """Validate and store as the next version. Returns {kind, code, version}."""
    t = validate_template(definition)
    versions = list_versions(org, t["kind"], t["code"])
    n = (versions[-1] if versions else 0) + 1
    stored = {**t, "version": n}
    get_store().put(_path(org, t["kind"], t["code"], n), json.dumps(stored, sort_keys=True, indent=1).encode())
    return {"kind": t["kind"], "code": t["code"], "version": n}


def get_template(org: str, kind: str, code: str, version: int) -> dict:
    try:
        return json.loads(get_store().get(_path(org, kind, code, version)))
    except ArtifactError as e:
        raise TemplateError([f"{kind} template {code} version {version} does not exist"]) from e

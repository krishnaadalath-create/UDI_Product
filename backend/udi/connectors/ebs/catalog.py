"""Versioned, overridable catalogue of Oracle E-Business Suite (EBS) integration actions.

WHAT IS AND IS NOT KNOWN. EBS has no single public integration API: customers expose PL/SQL packages and concurrent programs through Oracle Integrated SOA
Gateway (ISG) as REST services, and every installation deploys different services under different aliases. The URL shape (`/webservices/rest/<service>/<operation>/`),
the `<operation>_Input` / `RESTHeader` / `InputParameters` envelope and `OutputParameters` response follow Oracle's ISG REST documentation as understood by the authors.
They have NOT been verified against a live EBS instance (none was available). The concurrent-request actions assume a customer-deployed ISG wrapper around
FND_REQUEST / FND_CONCURRENT_REQUESTS (its parameter names are placeholders) because Oracle does not expose request submission over REST out of the box.
Everything is therefore data: every action carries `verified: False`, runs record the catalogue version + override digest, and a connection may override any part of any
action (`catalog_overrides`) so a mismatch found on a real instance is a configuration fix, not a code change.

Placeholders use the Fusion catalogue's rules: "{name}" in strings; a string that is exactly one placeholder keeps the value's type."""
from __future__ import annotations

import hashlib
import json
from typing import Any

import re
from urllib.parse import quote

from udi.connectors.fusion.catalog import CatalogError, _merge  # shared, tested machinery

LATEST = "1"
_SVC = "/webservices/rest/{service}/{operation}/"
_HDR = {"RESTHeader": "{rest_header}"}

# Concurrent request codes (FND_CONCURRENT_REQUESTS): phase P pending, R running, I inactive, C completed;
# status C normal, G warning, E error, X terminated, D cancelled (H on hold, W paused and others = still going).
REQUEST_STATUSES = {"ok": ["C"], "warning": ["G"], "error": ["E", "X", "D"]}

CATALOGS: dict[str, dict[str, dict]] = {
    "1": {
        "isg.call": {
            "kind": "rest", "method": "POST", "path": _SVC, "ok_statuses": [200], "envelope": "{operation}_Input",
            "body": {**_HDR, "InputParameters": "{input}"},
            "response": {"output_path": "OutputParameters", "status_path": "OutputParameters.X_RETURN_STATUS", "ok_values": ["S"], "message_path": "OutputParameters.X_MSG_DATA"},
            "verified": False, "notes": "ISG REST service call. Standard EBS APIs report X_RETURN_STATUS (S/E/U) and X_MSG_DATA inside a 200 answer; set status_path to null if yours does not."},
        "request.submit": {
            "kind": "rest", "method": "POST", "path": "/webservices/rest/{request_service}/submit_request/", "ok_statuses": [200], "envelope": "SUBMIT_REQUEST_Input",
            "body": {**_HDR, "InputParameters": {"P_APPLICATION": "{application}", "P_PROGRAM": "{program}", "P_DESCRIPTION": "{description}", "P_ARGUMENTS": "{arguments}"}},
            "response": {"request_id_path": "OutputParameters.X_REQUEST_ID", "status_path": "OutputParameters.X_RETURN_STATUS", "ok_values": ["S"], "message_path": "OutputParameters.X_MSG_DATA"},
            "verified": False, "notes": "ASSUMES a customer-deployed ISG wrapper around FND_REQUEST.SUBMIT_REQUEST. Service alias = connection setting request_service; parameter names are placeholders."},
        "request.status": {
            "kind": "rest", "method": "POST", "path": "/webservices/rest/{request_service}/get_request_status/", "ok_statuses": [200], "envelope": "GET_REQUEST_STATUS_Input",
            "body": {**_HDR, "InputParameters": {"P_REQUEST_ID": "{request_id}"}},
            "response": {"phase_path": "OutputParameters.X_PHASE_CODE", "status_path": "OutputParameters.X_STATUS_CODE", "message_path": "OutputParameters.X_COMPLETION_TEXT"},
            "statuses": REQUEST_STATUSES, "final_phases": ["C"],
            "verified": False, "notes": "ASSUMES a wrapper over FND_CONCURRENT_REQUESTS. A request is finished when its phase is C (or its status is already an error); statuses map status codes."},
    },
}

ALLOWED_KEYS = {"kind", "method", "path", "body", "response", "statuses", "ok_statuses", "final_phases", "envelope", "verified", "notes"}


def validate_overrides(overrides: dict, version: str = LATEST) -> None:
    if version not in CATALOGS:
        raise CatalogError(f"unknown catalog version '{version}'; available: {sorted(CATALOGS)}")
    for code, patch in overrides.items():
        if code not in CATALOGS[version]:
            raise CatalogError(f"unknown action '{code}'; known: {sorted(CATALOGS[version])}")
        if not isinstance(patch, dict):
            raise CatalogError(f"override for '{code}' must be an object")
        bad = set(patch) - ALLOWED_KEYS
        if bad:
            raise CatalogError(f"{code}: unsupported key(s) {sorted(bad)}")
        p = patch.get("path")
        if p is not None and (not isinstance(p, str) or not p.startswith("/") or "://" in p or ".." in p.split("/") or p.startswith("//")):
            raise CatalogError(f"{code}: path must be absolute-path-only (start with '/', no scheme or host, no '..') so requests stay on the configured host")
        if patch.get("method") is not None and patch["method"] not in ("GET", "POST", "PUT", "PATCH"):
            raise CatalogError(f"{code}: method must be GET, POST, PUT or PATCH")
        if patch.get("kind") not in (None, "rest"):
            raise CatalogError(f"{code}: only kind 'rest' exists in the EBS catalogue")


class Catalog:
    def __init__(self, version: str = LATEST, overrides: dict | None = None):
        overrides = overrides or {}
        validate_overrides(overrides, version)
        self.version, self.overrides = version, overrides
        self.actions = {c: _merge(a, overrides.get(c, {})) for c, a in CATALOGS[version].items()}
        self.digest = hashlib.sha256(json.dumps(overrides, sort_keys=True).encode()).hexdigest()[:12] if overrides else "none"

    def action(self, code: str) -> dict:
        try:
            return self.actions[code]
        except KeyError as e:
            raise CatalogError(f"unknown action '{code}'") from e

    def describe(self) -> dict:
        return {"catalog_version": self.version, "override_digest": self.digest,
                "actions": {c: {"kind": a["kind"], "verified": a.get("verified", False), "notes": a.get("notes", "")} for c, a in self.actions.items()}}


_PH = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def render(obj: Any, vars: dict[str, Any], *, encode: bool = False) -> Any:
    """Substitute {placeholders}. A string that is exactly one placeholder keeps the value's type (lists, numbers, None -> JSON null: unlike the Fusion catalogue
    there is no '#NULL' literal in EBS). encode=True URL-encodes substituted values (paths)."""
    if isinstance(obj, str):
        m = _PH.fullmatch(obj)
        if m and not encode:
            return _lookup(vars, m.group(1))
        return _PH.sub(lambda mm: (quote("" if (v := _lookup(vars, mm.group(1))) is None else str(v), safe="") if encode
                                   else "" if (v := _lookup(vars, mm.group(1))) is None else str(v)), obj)
    if isinstance(obj, dict):
        return {k: render(v, vars, encode=encode) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render(v, vars, encode=encode) for v in obj]
    return obj


def _lookup(vars: dict, name: str) -> Any:
    if name not in vars:
        raise CatalogError(f"placeholder {{{name}}} has no value; available: {sorted(vars)}")
    return vars[name]

"""Versioned, overridable catalogue of Oracle Fusion integration actions.

NOTHING about Fusion's endpoints, request bodies, status vocabularies or response paths is hardcoded in connector code: it
lives here as data. The defaults below follow Oracle's published REST/SOAP documentation for release 11.13.18.05 as
understood by the authors and have NOT been verified against a live Oracle Fusion pod (none was available). Every action
therefore carries `verified: False` and a `notes` string, every run records which catalogue version + override digest it
used, and a connection may override any part of any action (`catalog_overrides`) so a mismatch discovered on a real pod is
a configuration fix, not a code change.

Placeholders: "{name}" inside strings. A string that is exactly one placeholder keeps the value's type (numbers, bools);
inside longer strings (and in paths/params) values are stringified and URL-encoded where noted."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any
from urllib.parse import quote

LATEST = "1"
_ERP = "/fscmRestApi/resources/{api_version}/erpintegrations"
_HCM = "/hcmRestApi/resources/{api_version}"

ESS_STATUSES = {"ok": ["SUCCEEDED"], "warning": ["WARNING"],
                "error": ["ERROR", "ERROR_MANUAL_RECOVERY", "CANCELLED", "EXPIRED", "FAILED"]}  # anything else = still running

CATALOGS: dict[str, dict[str, dict]] = {
    "1": {
        "erp.upload_ucm": {
            "kind": "rest", "method": "POST", "path": _ERP, "ok_statuses": [200, 201],
            "body": {"OperationName": "uploadFileToUCM", "DocumentContent": "{content_b64}", "ContentType": "{content_type}",
                     "FileName": "{file_name}", "DocumentAccount": "{account}"},
            "response": {"id_path": "DocumentId"},
            "verified": False, "notes": "ERP Integrations REST: uploadFileToUCM. Used for HDL packages."},
        "erp.import_bulk": {
            "kind": "rest", "method": "POST", "path": _ERP, "ok_statuses": [200, 201],
            "body": {"OperationName": "importBulkData", "DocumentContent": "{content_b64}", "ContentType": "zip", "FileName": "{file_name}",
                     "DocumentAccount": "{account}", "JobName": "{job_name}", "ParameterList": "{parameter_list}",
                     "JobOptions": "{job_options}", "CallbackURL": "#NULL", "NotificationCode": "{notification_code}"},
            "response": {"request_id_path": "ReqstId", "document_id_path": "DocumentId"},
            "verified": False, "notes": "ERP Integrations REST: importBulkData = upload to UCM + submit the import job in one call (FBDI)."},
        "ess.submit": {
            "kind": "rest", "method": "POST", "path": _ERP, "ok_statuses": [200, 201],
            "body": {"OperationName": "submitESSJobRequest", "JobPackageName": "{job_package}", "JobDefName": "{job_def}",
                     "ESSParameters": "{parameters}"},
            "response": {"request_id_path": "ReqstId"},
            "verified": False, "notes": "ERP Integrations REST: submitESSJobRequest."},
        "ess.status": {
            "kind": "rest", "method": "GET", "path": _ERP, "params": {"finder": "ESSJobStatusRF;requestId={request_id}"},
            "response": {"status_path": "items[0].RequestStatus"}, "statuses": ESS_STATUSES,
            "verified": False, "notes": "ESSJobStatusRF finder. Status vocabulary is configurable in `statuses`."},
        "ess.details": {
            "kind": "rest", "method": "GET", "path": _ERP,
            "params": {"finder": "ESSExecutionDetailsRF;requestId={request_id},fileType={file_type}"},
            "response": {"content_path": "items[0].DocumentContent"},
            "verified": False, "notes": "ESSExecutionDetailsRF finder: base64 (zip or text) of the job log/output."},
        "bip.run_report": {
            "kind": "soap", "path": "/xmlpserver/services/ExternalReportWSSService",
            "namespace": "http://xmlns.oracle.com/oxp/service/PublicReportService", "operation": "runReport",
            "response": {"bytes_path": "runReportResponse/runReportReturn/reportBytes"},
            "verified": False, "notes": "BI Publisher ExternalReportWSSService runReport; returns the report base64-encoded."},
        "hdl.submit": {
            "kind": "rest", "method": "POST", "path": _HCM + "/dataLoadDataSets", "ok_statuses": [200, 201],
            "body": {"contentId": "{content_id}", "fileAction": "IMPORT_AND_LOAD"},
            "response": {"id_path": "DataSetId"},
            "verified": False, "notes": "BEST EFFORT: HCM Data Loader submission resource. Field names must be confirmed on your pod."},
        "hdl.status": {
            "kind": "rest", "method": "GET", "path": _HCM + "/dataLoadDataSets/{data_set_id}",
            "response": {"status_path": "DataSetStatusCode"},
            "statuses": {"ok": ["COMPLETED", "ORA_SUCCESS"], "warning": ["COMPLETED_WITH_ERRORS", "ORA_WARNING"],
                         "error": ["ERROR", "FAILED", "CANCELLED", "ORA_ERROR"]},
            "verified": False, "notes": "BEST EFFORT: confirm status field and codes on your pod; override `statuses`/`response`."},
        "hdl.messages": {
            "kind": "rest", "method": "GET", "path": _HCM + "/dataLoadDataSets/{data_set_id}/child/messages",
            "response": {"items_path": "items", "message_path": "MessageText"},
            "verified": False, "notes": "BEST EFFORT: confirm the messages child resource on your pod."},
    },
}

ALLOWED_KEYS = {"kind", "method", "path", "params", "body", "response", "statuses", "ok_statuses", "namespace", "operation", "verified", "notes"}
_PH = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class CatalogError(Exception):
    pass


def _merge(base: Any, over: Any) -> Any:
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            if v is None:
                out.pop(k, None)  # null removes a key
            else:
                out[k] = _merge(base.get(k), v) if k in base else copy.deepcopy(v)
        return out
    return copy.deepcopy(over)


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
        if "path" in patch and (not isinstance(patch["path"], str) or not patch["path"].startswith("/") or "://" in patch["path"]
                                or ".." in patch["path"].split("/") or patch["path"].startswith("//")):
            raise CatalogError(f"{code}: path must be absolute-path-only (start with '/', no scheme or host, no '..') so requests stay on the configured host")
        if patch.get("method") is not None and patch["method"] not in ("GET", "POST", "PUT", "PATCH"):
            raise CatalogError(f"{code}: method must be GET, POST, PUT or PATCH")
        if patch.get("kind") not in (None, "rest", "soap"):
            raise CatalogError(f"{code}: kind must be rest or soap")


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


def render(obj: Any, vars: dict[str, Any], *, encode: bool = False) -> Any:
    """Substitute {placeholders}. encode=True URL-encodes substituted values (for paths and query strings)."""
    if isinstance(obj, str):
        m = _PH.fullmatch(obj)
        if m and not encode:
            return _lookup(vars, m.group(1))
        return _PH.sub(lambda mm: (quote(str(_lookup(vars, mm.group(1))), safe="") if encode else str(_lookup(vars, mm.group(1)))), obj)
    if isinstance(obj, dict):
        return {k: render(v, vars, encode=encode) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render(v, vars, encode=encode) for v in obj]
    return obj


def _lookup(vars: dict, name: str) -> Any:
    if name not in vars:
        raise CatalogError(f"placeholder {{{name}}} has no value; available: {sorted(vars)}")
    v = vars[name]
    return "#NULL" if v is None else v  # Fusion's literal for "no value" in ParameterList-style fields

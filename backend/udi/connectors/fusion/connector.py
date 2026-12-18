"""Oracle Fusion connector: one logical connection, several integration actions selected by the object prefix.

  Source objects                              Target objects
    rest:<resource path>   REST resource        fbdi:<TEMPLATE>@<version>   FBDI zip -> UCM -> import job -> poll
    bip:<report path>      BI Publisher report  hdl:<TEMPLATE>@<version>    HDL zip -> UCM -> data set load -> poll
                                                ess:submit                  submit + poll an ESS job (no data)
                                                rest:<resource path>        create/upsert through the REST API

Connection settings: base_url (https://<pod>.oraclecloud.com), api_version, auth_type (basic|bearer|oauth2_client_credentials) +
credentials (secrets), catalog_version, catalog_overrides (JSON), timeout/retry/rate settings, test_path.
See docs/ORACLE_FUSION.md: the action catalogue is UNVERIFIED against a live pod and every action is overridable."""
from __future__ import annotations

import base64
import csv
import io
import json
import re
from typing import Iterator, Optional

from defusedxml import ElementTree as SafeET

from udi.artifacts import get_store
from udi.connectors.fusion.catalog import CatalogError, render
from udi.connectors.fusion.client import FusionClient
from udi.connectors.fusion.files import FileProblems, TemplateError, format_records, template_columns
from udi.connectors.fusion.load import FusionLoad
from udi.connectors.fusion.templates import get_template
from udi.connectors.http_common import dig
from udi.connectors.rest_connector import RestConnector
from udi.connectors.soap_connector import SoapConnector, _flat_el, _local
from udi.sdk import (Capabilities, ConnectionConfig, Connector, ConnectorError, FieldSchema, ObjectSchema, RecordBatch, WriteResult)

_OBJ = re.compile(r"^(rest|bip|fbdi|hdl|ess):(.*)$")


def parse_object(name: str) -> tuple[str, str, int | None]:
    m = _OBJ.match(str(name).strip())
    if not m:
        raise ConnectorError("object must start with rest:, bip:, fbdi:, hdl: or ess:", "INVALID_CONFIG")
    kind, rest = m.groups()
    ver = None
    if kind in ("fbdi", "hdl"):
        if "@" not in rest or not rest.rsplit("@", 1)[1].isdigit():
            raise ConnectorError(f"{kind} objects must name an explicit template version, e.g. {kind}:MY_TEMPLATE@1 (a published flow must not change behaviour silently)", "INVALID_CONFIG")
        rest, v = rest.rsplit("@", 1)
        ver = int(v)
    return kind, rest, ver


class FusionConnector(Connector):
    def __init__(self, config: ConnectionConfig):
        self.s = dict(config.settings)
        self.org = str(self.s.get("_org_id") or "default")
        self._client: FusionClient | None = None
        self._rest: RestConnector | None = None
        self._soap: SoapConnector | None = None
        self._loads: dict[tuple[str, str], FusionLoad] = {}

    @classmethod
    def capabilities(cls) -> Capabilities:
        return Capabilities(connector_type="fusion", can_read=True, can_write=True, schema_discovery=True, pagination=True, bulk=True,
                            idempotency=True,  # spooled chunks are exactly reconcilable; the remote job is guarded by the phase machine
                            async_jobs=True, auth_methods=["basic", "bearer", "oauth2_client_credentials"], secure_agent_compatible=True)

    @property
    def client(self) -> FusionClient:
        if self._client is None:
            self._client = FusionClient(self.s)
        return self._client

    def validate_config(self, config: ConnectionConfig) -> list[str]:
        s, probs = config.settings, []
        base = str(s.get("base_url", ""))
        if not base.startswith(("https://", "http://")) or "@" in base.split("//", 1)[-1].split("/", 1)[0]:
            probs.append("base_url must be an absolute URL without credentials, e.g. https://acme.fa.us2.oraclecloud.com")
        if (s.get("auth_type") or "none") == "none":
            probs.append("Fusion requires authentication: set auth_type to basic, bearer or oauth2_client_credentials")
        try:
            c = FusionClient(dict(s))
            probs += c.auth.validate()
            c.close()
        except ConnectorError as e:
            probs.append(str(e))
        return probs

    def close(self) -> None:
        for c in (self._client, self._rest, self._soap):
            try:
                if c:
                    c.close()
            except Exception:  # noqa: BLE001
                pass

    def test_connection(self) -> None:
        path = render(str(self.s.get("test_path") or "/fscmRestApi/resources/{api_version}/"), self.client.vars(), encode=False)
        h, p = {"Accept": "application/json"}, {}
        self.client.auth.apply(h, p)
        r = self.client.http.request("GET", self.client.base + path, headers=h, params=p)
        if not 200 <= r.status < 300:
            raise self.client.error(r, "connection test")

    def get_metadata(self) -> dict:
        return {**super().get_metadata(), **self.client.catalog.describe()}

    # ------------------------------------------------------------------ helpers
    def _rest_conn(self) -> RestConnector:
        if self._rest is None:
            self._rest = RestConnector(ConnectionConfig(connector_type="rest", settings=self.s))
        return self._rest

    def _template(self, kind: str, code: str, version: int) -> dict:
        try:
            t = get_template(self.org, kind, code, version)
        except TemplateError as e:
            raise ConnectorError(str(e), "TEMPLATE_NOT_FOUND", False) from e
        return t

    def _path(self, resource: str) -> str:
        try:
            return render(resource, self.client.vars(), encode=False)
        except CatalogError as e:
            raise ConnectorError(str(e), "INVALID_CONFIG") from e

    # ------------------------------------------------------------------ read
    def read(self, object_name, *, batch_size, cursor=None, options=None) -> Iterator[RecordBatch]:
        kind, rest, _ = parse_object(object_name)
        o = dict(options or {})
        if kind == "rest":
            pg = {"type": "offset", "limit_param": "limit", "offset_param": "offset", "has_more_path": "hasMore", **(o.get("pagination") or {})}
            params = {"onlyData": "true", **{k: v for k, v in (("q", o.get("q")), ("fields", o.get("fields")), ("orderBy", o.get("order_by"))) if v}, **(o.get("params") or {})}
            yield from self._rest_conn().read(self._path(rest), batch_size=batch_size, cursor=cursor,
                                              options={"records_path": o.get("records_path", "items"), "page_size": o.get("page_size", 100),
                                                       "pagination": pg, "params": params, "headers": o.get("headers")})
        elif kind == "bip":
            records = self._bip(rest, o)
            for i in range(0, len(records), max(1, batch_size)):
                yield RecordBatch(records=records[i:i + batch_size])
        else:
            raise ConnectorError(f"{kind}: objects can only be written, not read", "UNSUPPORTED")

    def _bip(self, report: str, o: dict) -> list[dict]:
        """Run a BI Publisher report through the catalogue's SOAP action and parse its (base64) output into records."""
        try:
            a = self.client.catalog.action("bip.run_report")
        except CatalogError as e:
            raise ConnectorError(str(e), "CATALOG_ERROR") from e
        if self._soap is None:
            self._soap = SoapConnector(ConnectionConfig(connector_type="soap", settings={
                **self.s, "endpoint_url": self.client.base + a["path"], "namespace": a["namespace"], "soap_version": "1.1"}))
        fmt = str(o.get("format", "csv")).lower()
        if fmt not in ("csv", "xml"):
            raise ConnectorError("bip format must be csv or xml", "INVALID_CONFIG")
        items = [{"name": k, "values": {"item": [str(x) for x in (v if isinstance(v, list) else [v])]}} for k, v in (o.get("parameters") or {}).items()]
        params = {"reportRequest": {"reportAbsolutePath": report, "attributeFormat": fmt, "sizeOfDataChunkDownload": -1,
                                    "parameterNameValues": {"listOfParamNameValues": {"item": items}}}, "appParams": ""}
        body = self._soap._call(a["operation"], {"namespace": a["namespace"], "action": ""}, params, replay_safe=True)
        b64 = SoapConnector._find_text(body, a["response"]["bytes_path"])
        if not b64:
            raise ConnectorError("the report returned no content (check the report path and parameters)", "EMPTY")
        try:
            raw = base64.b64decode(b64)
        except ValueError as e:
            raise ConnectorError("the report content is not valid base64", "BAD_RESPONSE") from e
        if fmt == "csv":
            return [dict(r) for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig", errors="replace")))]
        try:
            root = SafeET.fromstring(raw, forbid_dtd=True)
        except Exception as e:  # noqa: BLE001
            raise ConnectorError("the report XML is not valid or contains a DTD", "BAD_RESPONSE") from e
        cur = [root]
        for part in [p for p in str(o.get("row_path", "")).split("/") if p]:
            cur = [c for el in cur for c in el if _local(c.tag) == part]
        if not o.get("row_path"):
            kids = list(root)
            cur = list(kids[0]) if len(kids) == 1 and len({_local(c.tag) for c in kids[0]}) == 1 else kids
        return [_flat_el(el) for el in cur]

    def discover_schema(self, object_name, options=None) -> ObjectSchema:
        kind, rest, ver = parse_object(object_name)
        if kind in ("fbdi", "hdl"):
            t = self._template(kind, rest, ver)  # type: ignore[arg-type]
            f = t["files"][0]
            tmap = {"integer": "integer", "number": "number", "boolean": "boolean"}
            return ObjectSchema(name=object_name, fields=[FieldSchema(name=c["name"], type=tmap.get(c.get("type", "string"), "string"), nullable=not c.get("required"))
                                                         for c in f["columns"]])
        rows: list[dict] = []
        for b in self.read(object_name, batch_size=100, options={**(options or {}), "page_size": 25, "pagination": {**((options or {}).get("pagination") or {}), "max_pages": 1}}):
            rows = b.records
            break
        if not rows:
            raise ConnectorError("no records were returned to infer a schema from", "EMPTY")
        from udi.connectors.files_common import infer
        cols: list[str] = []
        for r in rows:
            cols += [c for c in r if c not in cols]
        return ObjectSchema(name=object_name, fields=[FieldSchema(name=c, type=infer([r.get(c) for r in rows])) for c in cols])

    def target_columns(self, object_name: str, options: dict | None = None) -> list[str] | None:
        """Columns a target would receive (used by preview). None when the object has no fixed column list."""
        kind, rest, ver = parse_object(object_name)
        if kind in ("fbdi", "hdl"):
            t = self._template(kind, rest, ver)  # type: ignore[arg-type]
            return template_columns(t, (options or {}).get("file"))
        return None

    # ------------------------------------------------------------------ write
    def _load(self, object_name: str, o: dict) -> FusionLoad:
        run, target = o.get("run_id"), o.get("target_id")
        if not run or not target:
            raise ConnectorError("this connector must be run by the execution engine (run_id/target_id missing)", "INVALID_CONFIG")
        key = (str(run), str(target))
        if key not in self._loads:
            kind, rest, ver = parse_object(object_name)
            t = self._template(kind, rest, ver) if kind in ("fbdi", "hdl") else None  # type: ignore[arg-type]
            self._loads[key] = FusionLoad(kind=kind, template=t, options=o, client=self.client, store=get_store(), run_id=str(run), target_id=str(target))
        return self._loads[key]

    def prepare_write(self, object_name: str) -> None:
        kind, rest, ver = parse_object(object_name)
        if kind in ("fbdi", "hdl"):
            self._template(kind, rest, ver)  # type: ignore[arg-type]  # fail before any work if the template is missing

    def write(self, object_name, records, *, idempotency_key, options=None) -> WriteResult:
        o = dict(options or {})
        kind, rest, _ = parse_object(object_name)
        if kind == "rest":
            ro = {"method": o.get("method", "POST"), "headers": {**(o.get("headers") or {}), **({"Upsert-Mode": "true"} if o.get("upsert") else {})},
                  "mode": o.get("mode", "per_record"), "path_template": o.get("path_template"), "success_statuses": o.get("success_statuses"),
                  "duplicate_statuses": o.get("duplicate_statuses"), "id_path": o.get("id_path"), "idempotency_header": o.get("idempotency_header"),
                  "body_key": o.get("body_key"), "batch_max": o.get("batch_max", 100)}
            return self._rest_conn().write(self._path(rest), records, idempotency_key=idempotency_key, options={k: v for k, v in ro.items() if v is not None})
        if kind in ("bip",):
            raise ConnectorError("bip: objects can only be read", "UNSUPPORTED")
        run, target, seq = self._identity(idempotency_key, o)
        o["run_id"], o["target_id"] = run, target
        ld = self._load(object_name, o)
        if kind == "ess":
            return WriteResult(written=len(records))  # an ess target runs a job; records are not part of it
        if ld.chunk_exists(seq):
            return WriteResult(written=0, skipped_duplicate=True)
        try:
            f = format_records(ld.t, records, file_field=o.get("file_field"), operation_field=o.get("operation_field"), first_row_number=seq * int(o.get("chunk_size") or 1) + 1)  # position in the outgoing stream
        except FileProblems as e:
            raise ConnectorError(f"records do not satisfy the {kind.upper()} template: {e}", "VALIDATION_FAILED", False) from e
        ld.write_chunk(seq, f)
        return WriteResult(written=f.rows)

    @staticmethod
    def _identity(key: str, o: dict) -> tuple[str, str, int]:
        try:
            run, target, seq = str(key).rsplit(":", 2)
            return o.get("run_id") or run, o.get("target_id") or target, int(seq)
        except ValueError as e:
            raise ConnectorError("unexpected idempotency key format", "INVALID_CONFIG") from e

    def reconcile(self, object_name: str, idempotency_key: str) -> Optional[bool]:
        kind, rest, _ = parse_object(object_name)
        if kind not in ("fbdi", "hdl"):
            return None
        run, target, seq = self._identity(idempotency_key, {})
        store = get_store()
        from udi.connectors.fusion.load import _seg
        return store.exists(f"runs/{_seg(run)}/{_seg(target)}/spool/{seq:08d}.json")

    def finalize_write(self, object_name: str, *, options: dict | None = None) -> None:
        kind, rest, _ = parse_object(object_name)
        if kind not in ("fbdi", "hdl", "ess"):
            return
        o = dict(options or {})
        ld = self._load(object_name, o)
        ld.execute()  # raises ConnectorError on failure; persists results as artifacts

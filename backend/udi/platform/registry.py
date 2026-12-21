"""Resolve an organisation's logical connections to concrete connector configs for one environment.
Shared by the API (test/discover) and by workers (execution)."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from udi.agent.remote import RemoteConnector
from udi.connectors.csv_connector import CsvConnector
from udi.connectors.db_connector import DatabaseConnector
from udi.connectors.excel_connector import ExcelConnector
from udi.connectors.ebs import EbsConnector
from udi.connectors.fusion import FusionConnector
from udi.connectors.json_connector import JsonConnector
from udi.connectors.managed_files_connector import ManagedFilesConnector
from udi.connectors.rest_connector import RestConnector
from udi.connectors.sftp_connector import SftpConnector
from udi.connectors.soap_connector import SoapConnector
from udi.connectors.xml_connector import XmlConnector
from udi.platform import models as m
from udi.platform.security import SecretsProvider
from udi.sdk import ConnectionConfig, ConnectorRegistry

CONNECTOR_TYPES = {"csv": CsvConnector, "json": JsonConnector, "excel": ExcelConnector, "database": DatabaseConnector,
                   "rest": RestConnector, "soap": SoapConnector, "sftp": SftpConnector, "fusion": FusionConnector, "ebs": EbsConnector,
                   "xml": XmlConnector, "managed_files": ManagedFilesConnector, "remote": RemoteConnector}


def build_registry(db: Session, org_id: str, env: m.Environment | None, secrets: SecretsProvider,
                   with_secrets: bool) -> ConnectorRegistry:
    reg = ConnectorRegistry()
    for name, cls in CONNECTOR_TYPES.items():
        reg.register_type(name, cls)
    for c in db.scalars(select(m.Connection).where(m.Connection.org_id == org_id)):
        cfg_settings: dict = {}
        if env:
            cfg = db.scalar(select(m.ConnectionEnvConfig).where(
                m.ConnectionEnvConfig.connection_id == c.id, m.ConnectionEnvConfig.environment_id == env.id))
            if cfg:
                cfg_settings = dict(cfg.settings)
                if cfg.agent_id:  # bound to a Secure Agent: run remotely; secrets are resolved ON THE AGENT, never here
                    reg.register_connection(c.code, ConnectionConfig(connector_type="remote", settings={
                        "_agent_id": cfg.agent_id, "_real_type": c.connector_type, "_org_id": org_id, "_settings": cfg_settings,
                        "_secret_refs": dict(cfg.secret_refs or {})}))
                    continue
                if with_secrets and cfg.secret_ref:
                    cfg_settings.update(secrets.get(cfg.secret_ref))
        cfg_settings = {k: v for k, v in cfg_settings.items() if not str(k).startswith("_")}  # reserved namespace: server-injected only
        cfg_settings["_env_id"] = env.id if env else ""  # managed files are scoped to an environment (server-injected, never user-settable)
        cfg_settings["_org_id"] = org_id  # tenant scope for connectors that keep per-organisation state (never user-settable)
        reg.register_connection(c.code, ConnectionConfig(connector_type=c.connector_type, settings=cfg_settings))
    return reg

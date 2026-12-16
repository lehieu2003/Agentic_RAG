"""Build connector instances from stored configuration."""

from __future__ import annotations

from typing import Dict, Set

from src.connectors.base import Connector as ConnectorImpl
from src.connectors.folder import FolderConnector
from src.models import Connector

# Config fields that define *which items exist*: changing them would swap the
# whole document set, so they are immutable (delete and recreate instead).
IDENTITY_FIELDS: Dict[str, Set[str]] = {
    "folder": {"path"},
    "s3": {"bucket", "prefix", "endpoint_url"},
    "web": {"sitemap_url", "urls"},
}


def build_connector(connector: Connector) -> ConnectorImpl:
    cfg = dict(connector.config or {})
    if connector.kind == "folder":
        return FolderConnector(cfg["path"])
    if connector.kind == "s3":
        from src.connectors.s3 import S3Connector

        return S3Connector(**{k: v for k, v in cfg.items() if k in S3Connector.CONFIG_KEYS})
    if connector.kind == "web":
        from src.connectors.web import WebConnector

        return WebConnector(**{k: v for k, v in cfg.items() if k in WebConnector.CONFIG_KEYS})
    raise ValueError(f"Unknown connector kind: {connector.kind}")

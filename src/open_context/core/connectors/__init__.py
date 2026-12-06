"""Connector factory."""

from __future__ import annotations

import os

from open_context.core.config import (
    FolderSourceConfig,
    PostgresSourceConfig,
    Settings,
    SourceConfig,
)
from open_context.core.connectors.folder import FolderConnector
from open_context.core.connectors.postgres import PostgresConnector, PostgresSourceError
from open_context.core.interfaces import Connector
from open_context.core.models import SourceInfo


def build_connector(cfg: SourceConfig) -> Connector:
    """Instantiate the connector for a configured source."""
    if isinstance(cfg, FolderSourceConfig):
        return FolderConnector(cfg.id, cfg.path)
    if isinstance(cfg, PostgresSourceConfig):
        dsn = os.environ.get(cfg.dsn_env, "")
        if not dsn:
            raise PostgresSourceError(
                f"{cfg.id}: environment variable {cfg.dsn_env} is not set "
                "(it must hold the connection string)"
            )
        return PostgresConnector(cfg, dsn)
    raise ValueError(f"unsupported source kind {cfg.kind!r}")  # pragma: no cover


def source_info(settings: Settings, cfg: SourceConfig) -> SourceInfo:
    """The store record for a configured source."""
    return SourceInfo(
        id=cfg.id,
        kind=cfg.kind,
        description=cfg.description,
        stale_after_days=settings.stale_after_days(cfg),
    )

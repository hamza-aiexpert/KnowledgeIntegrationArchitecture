"""Connector factory."""

from __future__ import annotations

from open_context.core.config import Settings, SourceConfig
from open_context.core.connectors.folder import FolderConnector
from open_context.core.interfaces import Connector
from open_context.core.models import SourceInfo


def build_connector(cfg: SourceConfig) -> Connector:
    """Instantiate the connector for a configured source."""
    if cfg.kind == "folder":
        return FolderConnector(cfg.id, cfg.path)
    raise ValueError(f"unsupported source kind {cfg.kind!r}")  # pragma: no cover


def source_info(settings: Settings, cfg: SourceConfig) -> SourceInfo:
    """The store record for a configured source."""
    return SourceInfo(
        id=cfg.id,
        kind=cfg.kind,
        description=cfg.description,
        stale_after_days=settings.stale_after_days(cfg),
    )

"""Configuration: one YAML file plus environment-variable overrides.

Resolution order for the config file: ``OC_CONFIG`` env var, else
``config/open_context.yaml`` in the working directory. Relative paths inside the
YAML are resolved against the YAML file's own directory, so the same file works
from any working directory and inside containers.

Secrets (database URLs) should come from the environment, never from the YAML
committed to the repo. ``Settings.redacted()`` is safe to log.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

DEFAULT_CONFIG_PATH = Path("config/open_context.yaml")


class DatabaseConfig(BaseModel):
    """Connection to the Open Context store (PostgreSQL + pgvector)."""

    url: str = ""


class EmbeddingConfig(BaseModel):
    """Which embedder to use. ``fake`` is deterministic and only for tests/dev."""

    provider: Literal["sentence-transformers", "fake"] = "sentence-transformers"
    model: str = "BAAI/bge-small-en-v1.5"
    dim: int = 384
    query_prefix: str = "Represent this sentence for searching relevant passages: "
    batch_size: int = 32


class ChunkingConfig(BaseModel):
    """Character-based chunking limits."""

    max_chars: Annotated[int, Field(gt=100)] = 1200
    overlap_chars: Annotated[int, Field(ge=0)] = 150

    @model_validator(mode="after")
    def _overlap_smaller(self) -> ChunkingConfig:
        if self.overlap_chars >= self.max_chars // 2:
            raise ValueError("overlap_chars must be less than half of max_chars")
        return self


class FreshnessConfig(BaseModel):
    """Default staleness threshold for sources that do not set their own."""

    default_stale_after_days: Annotated[int, Field(gt=0)] = 180


class RetrievalConfig(BaseModel):
    """Hybrid search tuning."""

    default_k: Annotated[int, Field(gt=0)] = 8
    max_k: Annotated[int, Field(gt=0)] = 50
    candidates: Annotated[int, Field(gt=0)] = 50
    """Candidates taken from each of the vector and keyword lists before fusion."""
    rrf_k: Annotated[int, Field(gt=0)] = 60
    """Reciprocal-rank-fusion constant: score = sum(1 / (rrf_k + rank))."""
    hnsw_ef_search: Annotated[int, Field(gt=0)] = 100
    report_hidden_count: bool = True
    """Report how many top-k results were hidden by access rules (a count only).
    This reveals that matching restricted content exists; disable if unwanted."""


class IdentityConfig(BaseModel):
    """Demo identity directory (user -> groups). Not authentication."""

    directory: Path = Path("users.yaml")


class FolderSourceConfig(BaseModel):
    """A local folder of documents. ACLs come from ``_acl.yaml`` manifests."""

    kind: Literal["folder"] = "folder"
    id: str
    description: str = ""
    path: Path
    stale_after_days: int | None = None


SourceConfig = FolderSourceConfig


class Settings(BaseModel):
    """Root configuration object."""

    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)
    freshness: FreshnessConfig = Field(default_factory=FreshnessConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    identity: IdentityConfig = Field(default_factory=IdentityConfig)
    sources: list[SourceConfig] = Field(default_factory=list)

    def source(self, source_id: str) -> SourceConfig:
        """Return the configured source with ``source_id``."""
        for s in self.sources:
            if s.id == source_id:
                return s
        raise KeyError(f"unknown source {source_id!r}")

    def stale_after_days(self, source: SourceConfig) -> int:
        """Effective staleness threshold for ``source``."""
        return source.stale_after_days or self.freshness.default_stale_after_days

    def redacted(self) -> dict[str, Any]:
        """A dict view that is safe to log (no credentials)."""
        data = self.model_dump(mode="json")
        data["database"]["url"] = _redact_url(self.database.url)
        return data


def _redact_url(url: str) -> str:
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    return f"{scheme}://***@{rest.split('@', 1)[1]}"


def _resolve(base: Path, p: Path) -> Path:
    return p if p.is_absolute() else (base / p).resolve()


def load_settings(path: Path | None = None) -> Settings:
    """Load settings from YAML and apply environment overrides.

    Env overrides: ``OC_DATABASE_URL``, ``OC_EMBEDDING_PROVIDER``.
    """
    cfg_path = path or Path(os.environ.get("OC_CONFIG", DEFAULT_CONFIG_PATH))
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        raw = loaded or {}
    elif path is not None or "OC_CONFIG" in os.environ:
        raise FileNotFoundError(f"config file not found: {cfg_path}")

    settings = Settings.model_validate(raw)
    base = cfg_path.resolve().parent

    settings.identity.directory = _resolve(base, settings.identity.directory)
    for s in settings.sources:
        s.path = _resolve(base, s.path)

    if url := os.environ.get("OC_DATABASE_URL"):
        settings.database.url = url
    if provider := os.environ.get("OC_EMBEDDING_PROVIDER"):
        settings.embedding = settings.embedding.model_copy(update={"provider": provider})
        settings.embedding = EmbeddingConfig.model_validate(settings.embedding.model_dump())

    ids = [s.id for s in settings.sources]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate source ids in config: {ids}")
    return settings

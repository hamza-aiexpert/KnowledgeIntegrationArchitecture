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
import re
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, Discriminator, Field, Tag, model_validator

from open_context.core.models import Principal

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


_LLM_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_HTTP_URL_RE = re.compile(r"https?://[^\s/]+(/[^\s]*)?")
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


class LLMConfig(BaseModel):
    """Answer generation and the optional ontology review: ``none``, ``ollama`` or ``openai``.

    The default is the local Ollama server. The model only ever receives passages
    the caller may already read (see D44); the ontology review pass (D52) sends
    schema names, not row content. With ``openai``, or an Ollama server on another
    machine, that text leaves this machine (D46).
    """

    provider: Literal["none", "ollama", "openai"] = "none"
    model: str = "qwen2.5:7b"
    ollama_url: str = "http://127.0.0.1:11434"
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key_env: str = "OPENAI_API_KEY"
    """Name of the environment variable holding the OpenAI key (never the key)."""
    timeout_s: Annotated[float, Field(gt=0, le=900)] = 180.0
    temperature: Annotated[float, Field(ge=0, le=2)] = 0.1
    num_ctx: Annotated[int, Field(ge=1024)] = 8192
    """Context window requested from Ollama (its default is often too small); Ollama only."""
    max_output_tokens: Annotated[int, Field(gt=0, le=8192)] = 600
    max_passages: Annotated[int, Field(gt=0, le=20)] = 6
    """Top-k permitted passages given to the model (default ``k`` for answers)."""
    max_context_chars: Annotated[int, Field(ge=1000)] = 12000
    """Passages are added in rank order until this many characters."""

    @model_validator(mode="after")
    def _check(self) -> LLMConfig:
        for name in ("ollama_url", "openai_base_url"):
            if not _HTTP_URL_RE.fullmatch(getattr(self, name)):
                raise ValueError(f"llm.{name} must be an http(s) URL")
        if not _ENV_NAME_RE.fullmatch(self.openai_api_key_env):
            raise ValueError("llm.openai_api_key_env must be an environment variable name")
        if not _LLM_MODEL_RE.fullmatch(self.model):
            raise ValueError(f"invalid llm.model {self.model!r}")
        return self


class IdentityConfig(BaseModel):
    """Demo identity directory (user -> groups). Not authentication."""

    directory: Path = Path("users.yaml")


class ProposalConfig(BaseModel):
    """Candidate ontology proposals from new document chunks (local Ollama).

    ``enabled`` makes ``oc watch`` run a proposal after a re-ingest. The draft is
    validated and written. With ``auto_apply`` the watcher also adds the new types
    and relations to ``graph.ontology`` (add-only, validated, previous file backed
    up to ``backup_dir``; D60). Document text is sent only to a local Ollama server.
    """

    enabled: bool = False
    max_chunks: Annotated[int, Field(ge=1, le=500)] = 40
    max_chars: Annotated[int, Field(ge=1000, le=200_000)] = 20_000
    out: Path | None = None
    """Candidate file. None: ``ontology.proposed.yaml`` next to ``ontology``."""
    auto_apply: bool = False
    backup_dir: Path = Path("ontology_backups")


class AdminConfig(BaseModel):
    """Admin actions in the UI/API: uploading files and editing ``_acl.yaml``.

    Allowed only to demo users in ``group``. This is a demo identity, not
    authentication, so these actions are as safe as the local-only binding.
    """

    group: str = Field(default="admins", pattern=r"^[a-z0-9][a-z0-9._-]*$")
    max_upload_mb: int = Field(default=20, ge=1, le=200)
    backup_dir: Path = Path("acl_backups")
    """Where a copy of every replaced ``_acl.yaml`` is kept (outside the sources)."""


class DebugConfig(BaseModel):
    """Developer aids. All off by default."""

    ingest_status: bool = False
    """Show what ingestion is doing (phase, source, time) as a banner in the UI (D59).
    It never includes file names or document counts."""


class GraphConfig(BaseModel):
    """Knowledge graph built from ingested rows (see ``core/ontology.py``)."""

    ontology: Path | None = None
    """Ontology file. None: no graph (the graph tools return nothing)."""
    proposal: ProposalConfig = Field(default_factory=ProposalConfig)


class FolderSourceConfig(BaseModel):
    """A local folder of documents. ACLs come from ``_acl.yaml`` manifests."""

    kind: Literal["folder"] = "folder"
    id: str
    description: str = ""
    path: Path
    stale_after_days: int | None = None


_PG_IDENT = r"[A-Za-z_][A-Za-z0-9_]{0,62}"
_PG_TABLE_RE = re.compile(rf"^{_PG_IDENT}\.{_PG_IDENT}$")
_PG_COLUMN_RE = re.compile(rf"^{_PG_IDENT}$")
_TEMPLATE_FIELD_RE = re.compile(r"\{([^{}]*)\}")
PgScalar = str | int | float | bool


class PgTableConfig(BaseModel):
    """One table of a Postgres source: which rows and columns become documents.

    ACL is per table and defaults to deny (empty = visible to nobody). The
    column list is an allow-list: columns not listed are never read.
    """

    name: str
    """``schema.table``."""
    key: Annotated[list[str], Field(min_length=1)]
    """Primary-key column(s): stable document URIs and citations."""
    columns: Annotated[list[str], Field(min_length=1)]
    """Columns rendered as text (key columns are always included)."""
    title: str | None = None
    """Title template using ``{column}`` placeholders, e.g. ``Customer: {name}``."""
    modified_column: str | None = None
    """Timestamp column used as the row's ``source_modified_at``."""
    where_equals: dict[str, PgScalar] = Field(default_factory=dict)
    """Row selection: only rows where every listed column equals the value."""
    row_limit: Annotated[int, Field(gt=0, le=1_000_000)] = 10_000
    describe: bool = True
    """Also ingest a document describing the table and its selected columns."""
    acl: tuple[Principal, ...] = ()

    @model_validator(mode="after")
    def _check_names(self) -> PgTableConfig:
        if not _PG_TABLE_RE.fullmatch(self.name):
            raise ValueError(f"table name must be 'schema.table', got {self.name!r}")
        referenced = [*self.key, *self.columns, *self.where_equals]
        if self.modified_column:
            referenced.append(self.modified_column)
        for col in referenced:
            if not _PG_COLUMN_RE.fullmatch(col):
                raise ValueError(f"{self.name}: invalid column name {col!r}")
        if self.title:
            for field in _TEMPLATE_FIELD_RE.findall(self.title):
                if field not in self.selected_columns:
                    raise ValueError(
                        f"{self.name}: title placeholder {{{field}}} is not a selected column"
                    )
        return self

    @property
    def schema_name(self) -> str:
        """Schema part of ``name``."""
        return self.name.split(".", 1)[0]

    @property
    def table_name(self) -> str:
        """Table part of ``name``."""
        return self.name.split(".", 1)[1]

    @property
    def selected_columns(self) -> list[str]:
        """Key columns, then the other selected columns, without duplicates."""
        return list(dict.fromkeys([*self.key, *self.columns]))


class PostgresSourceConfig(BaseModel):
    """A PostgreSQL database read in a read-only transaction.

    The connection string is never in the YAML: ``dsn_env`` names the
    environment variable holding it.
    """

    kind: Literal["postgres"] = "postgres"
    id: str
    description: str = ""
    dsn_env: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*$")]
    stale_after_days: int | None = None
    statement_timeout_ms: Annotated[int, Field(gt=0)] = 30_000
    tables: Annotated[list[PgTableConfig], Field(min_length=1)]

    @model_validator(mode="after")
    def _unique_tables(self) -> PostgresSourceConfig:
        names = [t.name for t in self.tables]
        if len(names) != len(set(names)):
            raise ValueError(f"{self.id}: duplicate tables {names}")
        return self


def _source_kind(value: Any) -> str:
    """Discriminator; ``kind`` defaults to ``folder`` for backwards compatibility."""
    if isinstance(value, dict):
        return str(value.get("kind", "folder"))
    return str(getattr(value, "kind", "folder"))


SourceConfig = Annotated[
    Annotated[FolderSourceConfig, Tag("folder")] | Annotated[PostgresSourceConfig, Tag("postgres")],
    Discriminator(_source_kind),
]


class Settings(BaseModel):
    """Root configuration object."""

    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)
    freshness: FreshnessConfig = Field(default_factory=FreshnessConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    identity: IdentityConfig = Field(default_factory=IdentityConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    graph: GraphConfig = Field(default_factory=GraphConfig)
    admin: AdminConfig = Field(default_factory=AdminConfig)
    debug: DebugConfig = Field(default_factory=DebugConfig)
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
        data["llm"]["ollama_url"] = _redact_url(self.llm.ollama_url)
        data["llm"]["openai_base_url"] = _redact_url(self.llm.openai_base_url)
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

    Env overrides: ``OC_DATABASE_URL``, ``OC_EMBEDDING_PROVIDER``, ``OC_LLM_PROVIDER``,
    ``OC_LLM_MODEL``, ``OC_OLLAMA_URL``, ``OC_OPENAI_BASE_URL``.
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
    if settings.graph.ontology is not None:
        settings.graph.ontology = _resolve(base, settings.graph.ontology)
    settings.admin.backup_dir = _resolve(base, settings.admin.backup_dir)
    settings.graph.proposal.backup_dir = _resolve(base, settings.graph.proposal.backup_dir)
    if settings.graph.proposal.out is not None:
        settings.graph.proposal.out = _resolve(base, settings.graph.proposal.out)
    for s in settings.sources:
        if isinstance(s, FolderSourceConfig):
            s.path = _resolve(base, s.path)

    if url := os.environ.get("OC_DATABASE_URL"):
        settings.database.url = url
    if provider := os.environ.get("OC_EMBEDDING_PROVIDER"):
        settings.embedding = settings.embedding.model_copy(update={"provider": provider})
        settings.embedding = EmbeddingConfig.model_validate(settings.embedding.model_dump())

    llm_env = {
        "provider": os.environ.get("OC_LLM_PROVIDER"),
        "model": os.environ.get("OC_LLM_MODEL"),
        "ollama_url": os.environ.get("OC_OLLAMA_URL"),
        "openai_base_url": os.environ.get("OC_OPENAI_BASE_URL"),
    }
    if overrides := {k: v for k, v in llm_env.items() if v}:
        settings.llm = LLMConfig.model_validate({**settings.llm.model_dump(), **overrides})

    ids = [s.id for s in settings.sources]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate source ids in config: {ids}")
    return settings

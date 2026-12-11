"""Configuration: one YAML file plus environment-variable overrides.

Resolution order for the config file: ``OC_CONFIG`` env var, else
``config/open_context.yaml`` in the working directory. Relative paths inside the
YAML are resolved against the YAML file's own directory, so the same file works
from any working directory and inside containers.

Secrets (database URLs) should come from the environment, never from the YAML
committed to the repo. ``Settings.redacted()`` is safe to log.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, Discriminator, Field, PrivateAttr, Tag, model_validator

from open_context.core.models import Principal

log = logging.getLogger(__name__)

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
_TG_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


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
    allow_remote_documents: bool = False
    """Let ontology proposals (D54) and entity extraction (D61) send document text
    to a model that is not a local Ollama server (OpenAI, a remote Ollama). Those
    read every new document whatever its ACL, so this sends confidential text
    off the machine. Off by default; set from the UI's Settings tab (D62)."""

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


class TrustGraphConfig(BaseModel):
    """A local TrustGraph used as the extraction engine (D63, a prototype).

    Documents are sent to it, one collection per distinct ACL, so its own store
    keeps documents with different readers apart. Nobody queries it directly:
    what it finds comes back into ``graph_extractions`` and follows our ACLs.
    """

    url: str = "http://127.0.0.1:8088"
    """API gateway. Must be a loopback address unless llm.allow_remote_documents."""
    token_env: str = "OC_TRUSTGRAPH_TOKEN"  # noqa: S105 (a variable name, not a token)
    """Environment variable with the gateway's bearer token (never stored or logged)."""
    flow: str = "oc-ontology"
    """Flow started from TrustGraph's ``ontology`` blueprint."""
    ontology_id: str = "open-context"
    wait_seconds: Annotated[int, Field(ge=10, le=3600)] = 300
    """How long to wait for TrustGraph to finish one document."""

    @model_validator(mode="after")
    def _check(self) -> TrustGraphConfig:
        if not _HTTP_URL_RE.fullmatch(self.url):
            raise ValueError("graph.extraction.trustgraph.url must be an http(s) URL")
        if not _ENV_NAME_RE.fullmatch(self.token_env):
            raise ValueError("graph.extraction.trustgraph.token_env must be a variable name")
        for name in ("flow", "ontology_id"):
            if not _TG_ID_RE.fullmatch(getattr(self, name)):
                raise ValueError(f"graph.extraction.trustgraph.{name} is not a valid id")
        return self


class ExtractionConfig(BaseModel):
    """Entities found in documents by the local LLM (D61, a prototype).

    ``enabled`` makes ``oc watch`` read a few documents per poll and ask the
    local Ollama model for entities of the ``types`` listed (None: every
    ontology type that no table mapping produces). Results are stored per
    document and merged into the graph with that document as their source.
    """

    enabled: bool = False
    types: list[str] | None = None
    max_documents_per_run: Annotated[int, Field(ge=1, le=100)] = 3
    max_chars: Annotated[int, Field(ge=1000, le=50_000)] = 6000
    """Text of one document sent to the model (its first chunks, in order)."""
    max_entities: Annotated[int, Field(ge=1, le=200)] = 30
    """Per document; extra entities in a reply are dropped."""
    engine: Literal["llm", "trustgraph"] = "llm"
    """``llm``: our own prompt (D61). ``trustgraph``: a local TrustGraph does the
    extraction with its ontology flow (D63); the result goes through the same checks."""
    trustgraph: TrustGraphConfig = Field(default_factory=TrustGraphConfig)


class GraphConfig(BaseModel):
    """Knowledge graph built from ingested rows (see ``core/ontology.py``)."""

    ontology: Path | None = None
    """Ontology file. None: no graph (the graph tools return nothing)."""
    proposal: ProposalConfig = Field(default_factory=ProposalConfig)
    extraction: ExtractionConfig = Field(default_factory=ExtractionConfig)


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
    runtime_file: Path = Path("runtime_settings.yaml")
    """LLM choices saved from the UI's Settings tab (D62). They override this file
    and the ``OC_LLM_*`` environment; the API and the watcher re-read it."""
    sources: list[SourceConfig] = Field(default_factory=list)
    _configured_llm: LLMConfig | None = PrivateAttr(default=None)
    """``llm`` from the config file and environment, before ``runtime_file``."""

    @property
    def configured_llm(self) -> LLMConfig:
        """The LLM settings without the Settings tab's changes."""
        return self._configured_llm or self.llm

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

    settings.runtime_file = _resolve(base, settings.runtime_file)
    settings._configured_llm = settings.llm
    settings.llm = with_runtime_llm(settings.llm, settings.runtime_file)

    ids = [s.id for s in settings.sources]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate source ids in config: {ids}")
    return settings


# -- LLM choices saved from the UI (D62) -------------------------------------------------

RUNTIME_LLM_KEYS = ("provider", "model", "allow_remote_documents")


def read_runtime_llm(path: Path) -> dict[str, Any]:
    """The LLM choices in ``path`` (only the keys the Settings tab writes); {} if none."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError) as e:
        log.warning("ignoring %s: %s", path.name, type(e).__name__)
        return {}
    llm = raw.get("llm") if isinstance(raw, dict) else None
    if not isinstance(llm, dict):
        return {}
    return {k: llm[k] for k in RUNTIME_LLM_KEYS if k in llm}


def with_runtime_llm(base: LLMConfig, path: Path) -> LLMConfig:
    """``base`` with the choices saved in ``path`` (``base`` if none or invalid)."""
    over = read_runtime_llm(path)
    if not over:
        return base
    try:
        return LLMConfig.model_validate({**base.model_dump(), **over})
    except ValueError:
        log.warning("ignoring invalid LLM settings in %s", path.name)
        return base


def write_runtime_llm(path: Path, choices: dict[str, Any]) -> None:
    """Save the Settings tab's LLM choices (validated by the caller), atomically."""
    data = {"llm": {k: choices[k] for k in RUNTIME_LLM_KEYS}}
    text = (
        "# Written by the Settings tab of the Open Context UI (D62). It overrides\n"
        "# llm.provider, llm.model and llm.allow_remote_documents from\n"
        "# open_context.yaml and the OC_LLM_* environment. Delete it to go back.\n"
        + yaml.safe_dump(data, sort_keys=False)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)

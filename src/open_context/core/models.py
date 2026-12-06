"""Core domain models shared by every layer (ingest, store, retrieval, API, MCP, UI).

Trust metadata (source, freshness, ACL) is part of the models themselves, not an
optional add-on: a chunk cannot be constructed without it.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

_PRINCIPAL_RE = re.compile(r"^(user|group):[a-z0-9][a-z0-9._-]*$")


def _check_principal(value: str) -> str:
    if not _PRINCIPAL_RE.fullmatch(value):
        raise ValueError(
            f"invalid principal {value!r}: expected 'user:<id>' or 'group:<id>' "
            "(lowercase letters, digits, '.', '_', '-')"
        )
    return value


Principal = Annotated[str, AfterValidator(_check_principal)]
"""An ACL principal, e.g. ``user:alice`` or ``group:engineering``."""


def _check_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value


AwareDatetime = Annotated[datetime, AfterValidator(_check_utc)]


class Location(BaseModel):
    """Where inside a document a piece of text came from (used for citations)."""

    model_config = ConfigDict(frozen=True)

    page: int | None = None
    heading_path: tuple[str, ...] = ()
    table: str | None = None
    row_key: str | None = None

    def describe(self) -> str:
        """Human-readable location, e.g. ``p. 3 > Leave policy``."""
        parts: list[str] = []
        if self.table:
            parts.append(f"table {self.table}")
        if self.row_key:
            parts.append(f"row {self.row_key}")
        if self.page is not None:
            parts.append(f"p. {self.page}")
        if self.heading_path:
            parts.append(" > ".join(self.heading_path))
        return ", ".join(parts) if parts else "whole document"


class Section(BaseModel):
    """A structurally coherent span of text produced by a parser or connector."""

    text: str
    location: Location = Field(default_factory=Location)


class RawDocument(BaseModel):
    """What a connector yields: one source item plus its trust metadata.

    Either ``data`` (bytes to be parsed according to ``media_type``) or
    ``sections`` (already-structured text, e.g. rendered database rows) is set.
    """

    uri: str
    title: str
    media_type: str
    modified_at: AwareDatetime
    acl: tuple[Principal, ...]
    data: bytes | None = None
    sections: list[Section] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    modified_at_basis: Literal["source", "observed"] = "source"
    """``source``: ``modified_at`` comes from the source (file mtime, a timestamp
    column). ``observed``: the source has no modification time, so ``modified_at``
    is the snapshot time; the pipeline keeps the previous value while the content
    hash is unchanged, i.e. it means "content last seen to change"."""


class ParsedDocument(BaseModel):
    """Parser output: a title and ordered sections."""

    title: str
    sections: list[Section]


class Document(BaseModel):
    """A stored document (one per source item)."""

    id: str
    source_id: str
    uri: str
    title: str
    media_type: str
    content_hash: str
    source_modified_at: AwareDatetime
    ingested_at: AwareDatetime
    acl: tuple[Principal, ...]
    metadata: dict[str, Any] = Field(default_factory=dict)


class Chunk(BaseModel):
    """A stored, embeddable unit of text with full provenance and ACL."""

    id: str
    document_id: str
    source_id: str
    source_uri: str
    ordinal: int
    text: str
    context: str = ""
    """Document title and heading path; indexed with the text, not shown as the snippet."""
    content_hash: str
    location: Location
    ingested_at: AwareDatetime
    source_modified_at: AwareDatetime
    acl: tuple[Principal, ...]
    embedding: list[float] | None = None


class SourceInfo(BaseModel):
    """A configured source as recorded in the store."""

    id: str
    kind: str
    description: str = ""
    stale_after_days: int
    last_ingested_at: AwareDatetime | None = None


class Identity(BaseModel):
    """A resolved caller. Groups are always resolved server-side, never client-supplied."""

    model_config = ConfigDict(frozen=True)

    user_id: str
    display_name: str
    groups: tuple[str, ...] = ()

    @property
    def principals(self) -> tuple[str, ...]:
        """All ACL principals this caller holds."""
        return (f"user:{self.user_id}", *(f"group:{g}" for g in self.groups))


class IngestReport(BaseModel):
    """Summary of one ingest run for one source."""

    source_id: str
    documents_seen: int = 0
    documents_written: int = 0
    documents_removed: int = 0
    chunks_written: int = 0
    errors: list[str] = Field(default_factory=list)
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None


# -- retrieval results ------------------------------------------------------------


class Citation(BaseModel):
    """Where a result came from, precise enough for a human to check it."""

    source_id: str
    source_uri: str
    document_id: str
    document_title: str
    location: Location
    label: str
    """Ready-to-display citation, e.g. ``Travel Policy, p. 2, Hotels and per diem``."""


class Freshness(BaseModel):
    """How current a result is, relative to its source's staleness threshold."""

    source_modified_at: AwareDatetime
    ingested_at: AwareDatetime
    age_days: int
    stale_after_days: int
    is_stale: bool


class SearchHit(BaseModel):
    """One permitted search result. Never constructed for content the caller may not see."""

    chunk_id: str
    document_id: str
    text: str
    score: float
    vector_rank: int | None
    keyword_rank: int | None
    citation: Citation
    freshness: Freshness


class SearchResults(BaseModel):
    """Results of one search call."""

    query: str
    hits: list[SearchHit]
    hidden_count: int | None = None
    """How many of the top-k results *without* access filtering the caller may not
    see. Only a number ever leaves the database; None when reporting is disabled."""


class DocumentPassage(BaseModel):
    """One permitted passage (chunk) of a document, in reading order."""

    chunk_id: str
    ordinal: int
    text: str
    citation: Citation


class DocumentView(BaseModel):
    """A whole document as one caller may see it."""

    document_id: str
    title: str
    source_id: str
    source_uri: str
    media_type: str
    freshness: Freshness
    passages: list[DocumentPassage]


# -- service-level records --------------------------------------------------------


class AuditEntry(BaseModel):
    """One recorded call into the core service."""

    id: int
    at: AwareDatetime
    user_id: str
    action: str
    channel: str
    query: str | None = None
    target_id: str | None = None
    returned_ids: list[str] = Field(default_factory=list)
    hidden_count: int | None = None
    status: str
    duration_ms: int | None = None


class FeedbackReceipt(BaseModel):
    """Acknowledgement of stored feedback."""

    feedback_id: int
    chunk_id: str
    rating: int


class SourceStatus(BaseModel):
    """A source as one caller sees it: counts cover only documents they may read."""

    id: str
    kind: str
    description: str
    stale_after_days: int
    last_ingested_at: AwareDatetime | None
    visible_documents: int
    stale_documents: int
    newest_modified_at: AwareDatetime | None
    status: str
    """``fresh``, ``has_stale_documents`` or ``never_ingested``."""


class DemoUser(BaseModel):
    """A selectable demo identity (NOT authentication)."""

    user_id: str
    display_name: str
    groups: list[str]


# -- answers (LLM) ----------------------------------------------------------------

AnswerStatus = Literal["answered", "no_answer", "uncited", "no_sources"]


class Answer(BaseModel):
    """A generated answer and the permitted passages it was generated from.

    ``sources`` are exactly the passages the model received, numbered from 1 in
    list order; ``[n]`` markers in ``text`` refer to them. ``text`` is set only
    when ``status`` is ``answered``: an answer that cites no source is withheld,
    so no generated text is ever returned without provenance.
    """

    query: str
    status: AnswerStatus
    """``answered``; ``no_answer`` (the passages do not answer it); ``uncited``
    (the model cited nothing, text withheld); ``no_sources`` (nothing permitted
    matched, the model was not called)."""
    text: str | None = None
    cited: list[int] = Field(default_factory=list)
    """Source numbers (1-based) the answer cites."""
    sources: list[SearchHit]
    model: str
    hidden_count: int | None = None
    uses_stale_sources: bool = False
    """True if any cited source is stale."""


# -- knowledge graph --------------------------------------------------------------

PropertyValue = str | int | float | bool


class GraphSource(BaseModel):
    """A document a graph item was built from (provenance)."""

    document_id: str
    title: str
    source_id: str
    source_uri: str
    freshness: Freshness


class EntitySummary(BaseModel):
    """An entity the caller may see, without details."""

    id: str
    type: str
    label: str


class EntitySearchResults(BaseModel):
    """Entities whose label or alias contains the query."""

    query: str
    type: str | None = None
    entities: list[EntitySummary]
    hidden_count: int | None = None
    """Matching entities the caller may not see. Only a number; None when
    ``retrieval.report_hidden_count`` is off."""


class EntityRelation(BaseModel):
    """One visible relation of an entity, in either direction."""

    predicate: str
    direction: Literal["out", "in"]
    """``out``: this entity is the subject; ``in``: it is the object."""
    entity: EntitySummary
    sources: list[GraphSource]


class EntityMention(BaseModel):
    """A permitted passage that names the entity."""

    chunk_id: str
    excerpt: str
    citation: Citation


class EntityView(BaseModel):
    """An entity as one caller may see it.

    It is returned only if the caller may read every document it was built from.
    Relations and mentions are filtered the same way; hidden ones are only counted.
    """

    id: str
    type: str
    label: str
    aliases: list[str]
    properties: dict[str, PropertyValue]
    sources: list[GraphSource]
    relations: list[EntityRelation]
    mentions: list[EntityMention]
    hidden_relations: int | None = None
    hidden_mentions: int | None = None
    """Counts only; None when ``retrieval.report_hidden_count`` is off."""


class GraphTypeInfo(BaseModel):
    """An entity type the caller can see at least one entity of."""

    name: str
    description: str
    properties: list[str]
    visible_entities: int


class GraphRelationInfo(BaseModel):
    """A relation the caller can see at least one instance of."""

    name: str
    description: str
    domain: str
    range: str
    cardinality: str


class GraphSchema(BaseModel):
    """The part of the ontology the caller has visible data for."""

    types: list[GraphTypeInfo]
    relations: list[GraphRelationInfo]


class GraphBuildReport(BaseModel):
    """Result of one graph build."""

    entities: int = 0
    relations: int = 0
    mentions: int = 0
    issues: list[str] = Field(default_factory=list)
    """Rows or links skipped because they break the ontology."""

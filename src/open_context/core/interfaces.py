"""Swappable component interfaces.

Every pluggable piece of Open Context is described here as a ``Protocol`` so an
implementation can be replaced without touching callers. Interfaces for later
slices are added when those slices land.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Protocol, runtime_checkable

from open_context.core.models import (
    Chunk,
    Document,
    DocumentView,
    Identity,
    ParsedDocument,
    RawDocument,
    SearchResults,
    SourceInfo,
)


@runtime_checkable
class Connector(Protocol):
    """Reads one source and yields documents with their trust metadata."""

    @property
    def source_id(self) -> str:
        """Stable id of the source this connector reads."""
        ...

    def iter_documents(self) -> Iterator[RawDocument]:
        """Yield every document currently in the source (a full snapshot)."""
        ...


@runtime_checkable
class Parser(Protocol):
    """Turns raw bytes of one media type into ordered, located sections."""

    def can_parse(self, media_type: str) -> bool:
        """Return True if this parser handles ``media_type``."""
        ...

    def parse(self, data: bytes, media_type: str, title_hint: str) -> ParsedDocument:
        """Parse ``data``. ``title_hint`` is used when the content has no title."""
        ...


@runtime_checkable
class Embedder(Protocol):
    """Maps text to fixed-size, L2-normalised vectors."""

    @property
    def model_id(self) -> str:
        """Identifier of the embedding model (stored with the index)."""
        ...

    @property
    def dim(self) -> int:
        """Vector dimension."""
        ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed passages for indexing."""
        ...

    def embed_query(self, text: str) -> list[float]:
        """Embed a search query (some models use a query-specific prefix)."""
        ...


class DocumentStore(Protocol):
    """Persistence for sources, documents and chunks."""

    def ensure_schema(self) -> None:
        """Create or migrate the schema. Idempotent."""
        ...

    def upsert_source(self, source: SourceInfo) -> None:
        """Create or update a source record."""
        ...

    def mark_source_ingested(self, source_id: str, at: datetime) -> None:
        """Record a successful ingest run for ``source_id``."""
        ...

    def replace_document(self, document: Document, chunks: Sequence[Chunk]) -> None:
        """Atomically replace a document and all its chunks (including ACLs)."""
        ...

    def remove_documents_not_in(self, source_id: str, keep_uris: Sequence[str]) -> int:
        """Delete documents of ``source_id`` whose uri is not in ``keep_uris``."""
        ...

    def list_documents(self, source_id: str) -> list[Document]:
        """All documents of a source (internal/admin use; not permission-filtered)."""
        ...

    def list_chunks(self, document_id: str) -> list[Chunk]:
        """All chunks of a document (internal/admin use; not permission-filtered)."""
        ...


class Retriever(Protocol):
    """Permission-aware search.

    ``principals`` are the caller's resolved ACL principals. Implementations MUST
    apply them inside the query that selects and ranks candidates, never by
    filtering results afterwards, and MUST return nothing for empty principals.
    """

    def search(self, query: str, principals: Sequence[str], k: int) -> SearchResults:
        """Return up to ``k`` permitted hits for ``query``.

        ``SearchResults.hidden_count`` may report how many of the top ``k``
        unfiltered results the caller may not see: a count only, never ids,
        titles or text.
        """
        ...


class AccessPolicy(Protocol):
    """Decides which ACL principals a caller holds.

    Queries filter on these principals inside SQL. ``can_read`` exists for
    defence-in-depth assertions on already-filtered data, never as the primary
    filter.
    """

    def principals_for(self, identity: Identity) -> tuple[str, ...]:
        """Validated principals for ``identity``."""
        ...

    def can_read(self, identity: Identity, acl: Sequence[str]) -> bool:
        """True if ``identity`` may read an item with ``acl``."""
        ...


class DocumentReader(Protocol):
    """Permission-aware access to a whole document."""

    def get_document(self, document_id: str, principals: Sequence[str]) -> DocumentView | None:
        """The document and its permitted passages, or None.

        None means "not found or not permitted"; the two are deliberately
        indistinguishable so callers cannot probe for existence.
        """
        ...


@runtime_checkable
class LLMProvider(Protocol):
    """Generates text from a system prompt and a user message.

    Implementations receive only passages the caller may read (the core builds
    the prompt from already-filtered hits). They must not log prompts or
    completions, and must raise ``open_context.core.llm.LLMError`` with a
    message that is safe to show to a user.
    """

    @property
    def model_id(self) -> str:
        """Provider and model, e.g. ``ollama:qwen2.5:7b`` (recorded in the audit log)."""
        ...

    def complete(self, system: str, user: str) -> str:
        """Return the model's reply to ``user`` under ``system``."""
        ...

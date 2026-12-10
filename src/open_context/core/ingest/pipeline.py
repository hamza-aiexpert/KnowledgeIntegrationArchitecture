"""Ingestion pipeline: connector -> parse -> chunk -> embed -> store.

Each run reads a whole source as a snapshot. A document whose content, ACL,
modification time, metadata and chunking settings all equal the stored version
is left as it is (no parsing, no embedding); every other document is rewritten
atomically, ACL included. Documents that disappeared from the source are
removed. Skipping is what makes adding one file to a folder with large PDFs
fast: only the new or changed files are parsed.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime

from open_context.core.config import ChunkingConfig
from open_context.core.ingest.chunker import chunk_sections
from open_context.core.interfaces import Connector, DocumentStore, Embedder
from open_context.core.models import Chunk, Document, IngestReport, RawDocument, SourceInfo
from open_context.core.parsers import ParserRegistry

log = logging.getLogger(__name__)


def sha256_hex(data: bytes | str) -> str:
    """Hex SHA-256 of bytes or UTF-8 text."""
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def document_id(source_id: str, uri: str) -> str:
    """Stable document id derived from source and uri."""
    return sha256_hex(f"{source_id}\x00{uri}")[:32]


def _content_hash(raw: RawDocument) -> str:
    if raw.data is not None:
        return sha256_hex(raw.data)
    sections = raw.sections or []
    return sha256_hex("\x1e".join(f"{s.location.model_dump_json()}\x1f{s.text}" for s in sections))


def _effective_modified(raw: RawDocument, previous: Document | None, content_hash: str) -> datetime:
    """``observed`` times (snapshot time) keep the stored value while content is unchanged."""
    if (
        raw.modified_at_basis == "observed"
        and previous is not None
        and previous.content_hash == content_hash
    ):
        return previous.source_modified_at
    return raw.modified_at


class IngestPipeline:
    """Runs one connector into the store."""

    def __init__(
        self,
        store: DocumentStore,
        embedder: Embedder,
        parsers: ParserRegistry,
        chunking: ChunkingConfig,
    ) -> None:
        self._store = store
        self._embedder = embedder
        self._parsers = parsers
        self._chunking = chunking

    def _metadata(self, raw: RawDocument) -> dict[str, object]:
        return {
            **raw.metadata,
            "modified_at_basis": raw.modified_at_basis,
            "chunking": f"{self._chunking.max_chars}/{self._chunking.overlap_chars}",
        }

    def is_unchanged(self, raw: RawDocument, previous: Document | None) -> bool:
        """True if the stored ``previous`` already matches ``raw`` exactly.

        Everything that affects what is stored or who may read it must match:
        content hash, ACL, media type, modification time, metadata (which
        includes the chunking settings) and, for pre-sectioned rows, the title.
        """
        if previous is None:
            return False
        content_hash = _content_hash(raw)
        return (
            previous.content_hash == content_hash
            and tuple(previous.acl) == tuple(raw.acl)
            and previous.media_type == raw.media_type
            and previous.source_modified_at == _effective_modified(raw, previous, content_hash)
            and previous.metadata == self._metadata(raw)
            and (raw.sections is None or previous.title == raw.title)
        )

    def build_document(
        self,
        source_id: str,
        raw: RawDocument,
        now: datetime,
        previous: Document | None = None,
    ) -> tuple[Document, list[Chunk]]:
        """Parse, chunk and embed one raw document (no I/O against the store).

        ``previous`` is the stored version of the same document, if any. It only
        matters for ``observed`` modification times (see ``RawDocument``).
        """
        if raw.sections is not None:
            title, sections = raw.title, raw.sections
        elif raw.data is not None:
            parsed = self._parsers.for_media_type(raw.media_type).parse(
                raw.data, raw.media_type, raw.title
            )
            title, sections = parsed.title, parsed.sections
        else:
            raise ValueError(f"{raw.uri}: neither data nor sections")

        content_hash = _content_hash(raw)
        modified_at = _effective_modified(raw, previous, content_hash)
        doc = Document(
            id=document_id(source_id, raw.uri),
            source_id=source_id,
            uri=raw.uri,
            title=title,
            media_type=raw.media_type,
            content_hash=content_hash,
            source_modified_at=modified_at,
            ingested_at=now,
            acl=raw.acl,
            metadata=self._metadata(raw),
        )
        drafts = chunk_sections(sections, self._chunking.max_chars, self._chunking.overlap_chars)
        contexts = [" > ".join((title, *d.location.heading_path)) for d in drafts]
        vectors = self._embedder.embed_documents(
            [f"{ctx}\n{d.text}" for ctx, d in zip(contexts, drafts, strict=True)]
        )
        chunks = []
        for i, (d, ctx, vec) in enumerate(zip(drafts, contexts, vectors, strict=True)):
            text_hash = sha256_hex(d.text)
            chunks.append(
                Chunk(
                    id=sha256_hex(f"{doc.id}\x00{i}\x00{text_hash}")[:32],
                    document_id=doc.id,
                    source_id=source_id,
                    source_uri=raw.uri,
                    ordinal=i,
                    text=d.text,
                    context=ctx,
                    content_hash=text_hash,
                    location=d.location,
                    ingested_at=now,
                    source_modified_at=modified_at,
                    acl=raw.acl,
                    embedding=vec,
                )
            )
        return doc, chunks

    def run(self, connector: Connector, source: SourceInfo) -> IngestReport:
        """Ingest a full snapshot of ``connector`` into the store."""
        started = datetime.now(UTC)
        report = IngestReport(source_id=source.id, started_at=started)
        self._store.upsert_source(source)
        previous = {d.uri: d for d in self._store.list_documents(source.id)}
        seen: list[str] = []
        failed = False
        for raw in connector.iter_documents():
            report.documents_seen += 1
            try:
                if self.is_unchanged(raw, previous.get(raw.uri)):
                    seen.append(raw.uri)
                    report.documents_unchanged += 1
                    continue
                doc, chunks = self.build_document(source.id, raw, started, previous.get(raw.uri))
                self._store.replace_document(doc, chunks)
            except Exception as e:  # keep going; one bad file must not stop the run
                failed = True
                log.exception("failed to ingest %s", raw.uri)
                report.errors.append(f"{raw.uri}: {type(e).__name__}: {e}")
                continue
            seen.append(raw.uri)
            report.documents_written += 1
            report.chunks_written += len(chunks)
            log.info("ingested %s (%d chunks)", raw.uri, len(chunks))
        # Fail closed: a document that failed to re-ingest is NOT in `seen`, so its
        # previous version is removed. Keeping it could keep a stale, looser ACL.
        # If the connector itself raises (e.g. a malformed ACL manifest), we never
        # get here: the run aborts and nothing is removed or marked ingested.
        report.documents_removed = self._store.remove_documents_not_in(source.id, seen)
        if not failed:
            self._store.mark_source_ingested(source.id, started)
        report.finished_at = datetime.now(UTC)
        return report

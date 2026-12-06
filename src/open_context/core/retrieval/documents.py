"""Permission-aware whole-document reads (``get_document``)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from open_context.core.models import Citation, DocumentPassage, DocumentView, Location
from open_context.core.policy import validate_principals
from open_context.core.retrieval.hybrid import citation_label, freshness_for
from open_context.core.store.db import Database

_DOC_SQL = """
SELECT d.id, d.title, d.source_id, d.uri, d.media_type, d.source_modified_at,
       d.ingested_at, s.stale_after_days
FROM documents d JOIN sources s ON s.id = d.source_id
WHERE d.id = %(doc_id)s AND d.acl && %(principals)s::text[]
"""

# Chunks are filtered on their own ACL too (defence in depth: chunk and document
# ACLs are written together, but a reader must never rely on that alone).
_CHUNKS_SQL = """
SELECT id, ordinal, text, location
FROM chunks
WHERE document_id = %(doc_id)s AND acl && %(principals)s::text[]
ORDER BY ordinal
"""


class PgDocumentReader:
    """``DocumentReader`` on PostgreSQL."""

    def __init__(
        self, db: Database, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._db = db
        self._clock = clock

    def get_document(self, document_id: str, principals: Sequence[str]) -> DocumentView | None:
        """See ``DocumentReader.get_document``."""
        principals = list(validate_principals(principals))
        if not principals or not document_id:
            return None
        params = {"doc_id": document_id, "principals": principals}
        with self._db.connection() as conn, conn.transaction():
            doc = conn.execute(_DOC_SQL, params).fetchone()
            if doc is None:
                return None
            rows = conn.execute(_CHUNKS_SQL, params).fetchall()
        passages = []
        for r in rows:
            loc = Location.model_validate(r["location"])
            passages.append(
                DocumentPassage(
                    chunk_id=r["id"],
                    ordinal=r["ordinal"],
                    text=r["text"],
                    citation=Citation(
                        source_id=doc["source_id"],
                        source_uri=doc["uri"],
                        document_id=doc["id"],
                        document_title=doc["title"],
                        location=loc,
                        label=citation_label(doc["title"], loc),
                    ),
                )
            )
        return DocumentView(
            document_id=doc["id"],
            title=doc["title"],
            source_id=doc["source_id"],
            source_uri=doc["uri"],
            media_type=doc["media_type"],
            freshness=freshness_for(
                doc["source_modified_at"],
                doc["ingested_at"],
                doc["stale_after_days"],
                self._clock(),
            ),
            passages=passages,
        )

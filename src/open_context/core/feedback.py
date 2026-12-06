"""Feedback on retrieval results (thumbs up/down plus optional comment)."""

from __future__ import annotations

from collections.abc import Sequence

from open_context.core.models import FeedbackReceipt
from open_context.core.policy import validate_principals
from open_context.core.store.db import Database

# The insert only succeeds if the chunk exists AND the caller may read it, in one
# statement, so feedback can't be used to probe for restricted chunk ids.
_INSERT = """
INSERT INTO feedback (user_id, chunk_id, document_id, source_id, chunk_hash, query,
                      rating, comment)
SELECT %(user_id)s, c.id, c.document_id, c.source_id, c.content_hash, %(query)s,
       %(rating)s, %(comment)s
FROM chunks c
WHERE c.id = %(chunk_id)s AND c.acl && %(principals)s::text[]
RETURNING id
"""


class FeedbackTargetNotFoundError(LookupError):
    """The chunk does not exist or the caller may not see it (indistinguishable)."""


class FeedbackStore:
    """Stores feedback against permitted chunks."""

    MAX_COMMENT = 2000

    def __init__(self, db: Database) -> None:
        self._db = db

    def submit(
        self,
        *,
        user_id: str,
        principals: Sequence[str],
        chunk_id: str,
        rating: int,
        comment: str | None,
        query: str | None,
    ) -> FeedbackReceipt:
        """Store feedback; raise ``FeedbackTargetNotFoundError`` if not permitted."""
        if rating not in (-1, 1):
            raise ValueError("rating must be -1 or 1")
        comment = (comment or "").strip() or None
        if comment is not None and len(comment) > self.MAX_COMMENT:
            raise ValueError(f"comment longer than {self.MAX_COMMENT} characters")
        params = {
            "user_id": user_id,
            "principals": list(validate_principals(principals)),
            "chunk_id": chunk_id,
            "rating": rating,
            "comment": comment,
            "query": query,
        }
        with self._db.connection() as conn:
            row = conn.execute(_INSERT, params).fetchone()
        if row is None:
            raise FeedbackTargetNotFoundError(chunk_id)
        return FeedbackReceipt(feedback_id=int(row["id"]), chunk_id=chunk_id, rating=rating)

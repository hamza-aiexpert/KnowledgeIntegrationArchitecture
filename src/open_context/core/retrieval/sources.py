"""Per-caller source status (Sources tab)."""

from __future__ import annotations

from collections.abc import Sequence

from open_context.core.ingest.activity import read_activity
from open_context.core.models import IngestActivity, SourceStatus
from open_context.core.policy import validate_principals
from open_context.core.store.db import Database

# Document counts only include documents the caller may read. Staleness uses the
# same rule as search results: whole days since modification > threshold.
_SQL = """
SELECT s.id, s.kind, s.description, s.stale_after_days, s.last_ingested_at,
       count(d.id) AS visible_documents,
       count(d.id) FILTER (
           WHERE floor(extract(epoch FROM now() - d.source_modified_at) / 86400)
                 > s.stale_after_days
       ) AS stale_documents,
       max(d.source_modified_at) AS newest_modified_at
FROM sources s
LEFT JOIN documents d ON d.source_id = s.id AND d.acl && %(principals)s::text[]
GROUP BY s.id
ORDER BY s.id
"""


class SourceStatusReader:
    """Lists sources with counts restricted to what the caller may read."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def list_sources(self, principals: Sequence[str]) -> list[SourceStatus]:
        """All configured sources; counts reflect only permitted documents."""
        params = {"principals": list(validate_principals(principals))}
        with self._db.connection() as conn:
            rows = conn.execute(_SQL, params).fetchall()
        out = []
        for r in rows:
            if r["last_ingested_at"] is None:
                status = "never_ingested"
            elif r["stale_documents"]:
                status = "has_stale_documents"
            else:
                status = "fresh"
            out.append(SourceStatus.model_validate({**r, "status": status}))
        return out

    def ingest_activity(self, lock_id: int) -> IngestActivity:
        """What ingestion is doing now (no file names or counts; see ``activity.py``)."""
        with self._db.connection() as conn:
            row = conn.execute("SELECT to_regclass('ingest_activity') IS NOT NULL AS ok").fetchone()
            if not row or not row["ok"]:
                return IngestActivity(enabled=True, phase="unknown")
            return read_activity(conn, lock_id)

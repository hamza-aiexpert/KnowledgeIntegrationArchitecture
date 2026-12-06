"""Audit log: every call into the core service, including denials and errors."""

from __future__ import annotations

from collections.abc import Sequence

from open_context.core.models import AuditEntry
from open_context.core.store.db import Database

_INSERT = """
INSERT INTO audit_log (user_id, principals, action, channel, query, target_id,
                       returned_ids, hidden_count, status, duration_ms)
VALUES (%(user_id)s, %(principals)s, %(action)s, %(channel)s, %(query)s, %(target_id)s,
        %(returned_ids)s, %(hidden_count)s, %(status)s, %(duration_ms)s)
RETURNING id
"""

_LIST = """
SELECT id, at, user_id, action, channel, query, target_id, returned_ids, hidden_count,
       status, duration_ms
FROM audit_log WHERE user_id = %(user_id)s ORDER BY at DESC, id DESC LIMIT %(limit)s
"""


class AuditLog:
    """Writes and reads the audit trail."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def record(
        self,
        *,
        user_id: str,
        principals: Sequence[str],
        action: str,
        channel: str,
        status: str,
        query: str | None = None,
        target_id: str | None = None,
        returned_ids: Sequence[str] = (),
        hidden_count: int | None = None,
        duration_ms: int | None = None,
    ) -> int:
        """Append one entry and return its id. Raises if it cannot be written."""
        with self._db.connection() as conn:
            row = conn.execute(
                _INSERT,
                {
                    "user_id": user_id,
                    "principals": list(principals),
                    "action": action,
                    "channel": channel,
                    "query": query,
                    "target_id": target_id,
                    "returned_ids": list(returned_ids),
                    "hidden_count": hidden_count,
                    "status": status,
                    "duration_ms": duration_ms,
                },
            ).fetchone()
        assert row is not None
        return int(row["id"])

    def list_for_user(self, user_id: str, limit: int) -> list[AuditEntry]:
        """Most recent entries for ``user_id`` only."""
        with self._db.connection() as conn:
            rows = conn.execute(_LIST, {"user_id": user_id, "limit": limit}).fetchall()
        return [AuditEntry.model_validate(r) for r in rows]

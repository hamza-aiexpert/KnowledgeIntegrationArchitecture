"""What ingestion is doing right now, for the UI's debug banner (D59).

The worker (``oc watch`` or ``oc ingest``) writes one row to ``ingest_activity``;
the API reads it. The row holds a phase, a source id and times. It never holds
file names or document counts: the banner is shown to every user, and either
would tell a user about documents they may not read.

Writing is best effort. If the table does not exist yet or the database is
briefly unreachable, ingestion carries on and the banner is simply out of date.
"""

from __future__ import annotations

import logging
from datetime import datetime

import psycopg

from open_context.core.models import IngestActivity, IngestPhase

log = logging.getLogger(__name__)

INGEST_LOCK_ID = 0x0C0_1A6E57
"""Advisory lock held for a whole ingest run (see ``runner.py``)."""

WORKING: frozenset[str] = frozenset({"ingesting", "extracting", "graph", "proposal"})
"""Phases during which the worker holds the ingest lock."""


def _table_exists(conn: psycopg.Connection[tuple[object, ...]]) -> bool:
    row = conn.execute("SELECT to_regclass('ingest_activity') IS NOT NULL").fetchone()
    return bool(row and row[0])


def record_activity(
    url: str, phase: IngestPhase, source_id: str | None = None, heartbeat_s: int | None = None
) -> None:
    """Store the current phase. ``started_at`` moves only when the phase or source changes."""
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            if not _table_exists(conn):
                return
            conn.execute(
                """
                INSERT INTO ingest_activity (id, phase, source_id, heartbeat_s)
                VALUES (1, %(phase)s, %(source)s, %(hb)s)
                ON CONFLICT (id) DO UPDATE SET
                    started_at = CASE
                        WHEN ingest_activity.phase = EXCLUDED.phase
                         AND ingest_activity.source_id IS NOT DISTINCT FROM EXCLUDED.source_id
                        THEN ingest_activity.started_at ELSE now() END,
                    phase = EXCLUDED.phase,
                    source_id = EXCLUDED.source_id,
                    heartbeat_s = EXCLUDED.heartbeat_s,
                    updated_at = now()
                """,
                {"phase": phase, "source": source_id, "hb": heartbeat_s},
            )
    except psycopg.Error as e:
        log.warning("cannot record ingest activity (%s)", type(e).__name__)


def read_activity(conn: psycopg.Connection[dict[str, object]], lock_id: int) -> IngestActivity:
    """The stored phase, checked against the ingest lock.

    A working phase whose lock is no longer held means the worker stopped part
    way (closed, crashed); it is reported as ``interrupted``. An idle or waiting
    watcher that has not written for three poll intervals is reported as
    ``stopped``.
    """
    row = conn.execute(
        """
        SELECT a.phase, a.source_id, a.started_at, a.updated_at, a.heartbeat_s, now() AS now,
               EXISTS (
                   SELECT 1 FROM pg_locks l
                   WHERE l.locktype = 'advisory' AND l.granted
                     AND l.database = (SELECT oid FROM pg_database
                                       WHERE datname = current_database())
                     AND l.classid = %(hi)s AND l.objid = %(lo)s AND l.objsubid = 1
               ) AS locked
        FROM ingest_activity a WHERE a.id = 1
        """,
        {"hi": (lock_id >> 32) & 0xFFFFFFFF, "lo": lock_id & 0xFFFFFFFF},
    ).fetchone()
    if row is None:
        return IngestActivity(enabled=True, phase="unknown")
    phase = str(row["phase"])
    now = row["now"]
    updated = row["updated_at"]
    heartbeat = row["heartbeat_s"]
    assert isinstance(now, datetime) and isinstance(updated, datetime)
    if phase in WORKING and not row["locked"]:
        phase = "interrupted"
    elif (
        phase in {"idle", "waiting"}
        and isinstance(heartbeat, int)
        and (now - updated).total_seconds() > 3 * heartbeat
    ):
        phase = "stopped"
    return IngestActivity.model_validate(
        {
            "enabled": True,
            "phase": phase,
            "source_id": row["source_id"],
            "started_at": row["started_at"],
            "updated_at": updated,
            "now": now,
        }
    )

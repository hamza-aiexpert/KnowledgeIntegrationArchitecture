"""Permission-aware reads of the knowledge graph.

Every query filters in SQL with ``oc_docs_visible`` (all source documents
readable) and, for mentions, the chunk ACL. Rows the caller may not see are only
ever counted inside the database; their ids, labels and text never reach Python.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from open_context.core.models import (
    Citation,
    EntityMention,
    EntityRelation,
    EntitySearchResults,
    EntitySummary,
    EntityView,
    GraphSource,
    Location,
)
from open_context.core.policy import validate_principals
from open_context.core.retrieval.hybrid import citation_label, freshness_for
from open_context.core.store.db import Database

MAX_RELATIONS = 100
MAX_MENTIONS = 20
EXCERPT_CHARS = 120

_VISIBLE_E = "oc_docs_visible(e.source_document_ids, %(p)s::text[])"

_FIND_MATCH = """
FROM graph_entities e
WHERE (%(type)s::text IS NULL OR e.type = %(type)s)
  AND (e.label ILIKE %(pat)s ESCAPE '\\'
       OR EXISTS (SELECT 1 FROM unnest(e.aliases) a WHERE a ILIKE %(pat)s ESCAPE '\\'))
"""
_FIND_SQL = f"""
SELECT e.id, e.type, e.label {_FIND_MATCH} AND {_VISIBLE_E}
ORDER BY (lower(e.label) = lower(%(q)s)) DESC, e.label, e.id
LIMIT %(k)s
"""
_FIND_HIDDEN_SQL = f"SELECT count(*) AS n {_FIND_MATCH} AND NOT {_VISIBLE_E}"

_ENTITY_SQL = (
    "SELECT e.id, e.type, e.label, e.aliases, e.properties, e.source_document_ids "  # noqa: S608
    f"FROM graph_entities e WHERE e.id = %(id)s AND {_VISIBLE_E}"
)

_DOCS_SQL = """
SELECT d.id, d.title, d.source_id, d.uri, d.source_modified_at, d.ingested_at,
       s.stale_after_days
FROM documents d JOIN sources s ON s.id = d.source_id
WHERE d.id = ANY (%(ids)s::text[]) AND d.acl && %(p)s::text[]
"""

_REL_FROM = """
FROM graph_relations r
JOIN graph_entities o
  ON o.id = CASE WHEN r.subject_id = %(id)s THEN r.object_id ELSE r.subject_id END
WHERE (r.subject_id = %(id)s OR r.object_id = %(id)s)
"""
_REL_VISIBLE = (
    "oc_docs_visible(r.source_document_ids, %(p)s::text[]) "
    "AND oc_docs_visible(o.source_document_ids, %(p)s::text[])"
)
_REL_SQL = f"""
SELECT r.predicate, CASE WHEN r.subject_id = %(id)s THEN 'out' ELSE 'in' END AS direction,
       o.id, o.type, o.label, r.source_document_ids
{_REL_FROM} AND {_REL_VISIBLE}
ORDER BY r.predicate, o.label, o.id
LIMIT {MAX_RELATIONS}
"""
_REL_HIDDEN_SQL = f"SELECT count(*) AS n {_REL_FROM} AND NOT ({_REL_VISIBLE})"

_MENTION_SQL = (
    "SELECT m.chunk_id, m.match_start, m.match_end, c.text, c.location, "  # noqa: S608
    f"""d.id AS doc_id, d.title, d.source_id, d.uri
FROM graph_mentions m
JOIN chunks c ON c.id = m.chunk_id
JOIN documents d ON d.id = c.document_id
WHERE m.entity_id = %(id)s AND c.acl && %(p)s::text[] AND d.acl && %(p)s::text[]
ORDER BY d.title, c.ordinal
LIMIT {MAX_MENTIONS}
"""
)
_MENTION_HIDDEN_SQL = """
SELECT count(*) AS n FROM graph_mentions m JOIN chunks c ON c.id = m.chunk_id
WHERE m.entity_id = %(id)s AND NOT (c.acl && %(p)s::text[])
"""

_TYPE_COUNTS_SQL = (
    "SELECT e.type, count(*) AS n FROM graph_entities e "  # noqa: S608
    f"WHERE {_VISIBLE_E} GROUP BY e.type"
)
_PREDICATE_COUNTS_SQL = """
SELECT r.predicate, count(*) AS n
FROM graph_relations r
JOIN graph_entities s ON s.id = r.subject_id
JOIN graph_entities o ON o.id = r.object_id
WHERE oc_docs_visible(r.source_document_ids, %(p)s::text[])
  AND oc_docs_visible(s.source_document_ids, %(p)s::text[])
  AND oc_docs_visible(o.source_document_ids, %(p)s::text[])
GROUP BY r.predicate
"""


def _like_pattern(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _excerpt(text: str, start: int, end: int) -> str:
    a, b = max(0, start - EXCERPT_CHARS), min(len(text), end + EXCERPT_CHARS)
    return ("…" if a > 0 else "") + " ".join(text[a:b].split()) + ("…" if b < len(text) else "")


class PgGraphReader:
    """Graph queries on PostgreSQL, filtered by the caller's principals."""

    def __init__(
        self,
        db: Database,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        *,
        report_hidden: bool = True,
    ) -> None:
        self._db = db
        self._clock = clock
        self._report_hidden = report_hidden
        """If False, hidden rows are not even counted (``retrieval.report_hidden_count``)."""

    def find_entities(
        self, query: str, principals: Sequence[str], k: int, type_name: str | None = None
    ) -> EntitySearchResults:
        """Visible entities whose label or alias contains ``query`` (case-insensitive)."""
        p = list(validate_principals(principals))
        params = {"p": p, "type": type_name, "pat": _like_pattern(query), "q": query, "k": k}
        with self._db.connection() as conn, conn.transaction():
            rows = conn.execute(_FIND_SQL, params).fetchall() if p else []
            hidden = self._count(conn, _FIND_HIDDEN_SQL, params)
        return EntitySearchResults(
            query=query,
            type=type_name,
            entities=[EntitySummary(id=r["id"], type=r["type"], label=r["label"]) for r in rows],
            hidden_count=hidden,
        )

    def get_entity(self, entity_id: str, principals: Sequence[str]) -> EntityView | None:
        """The entity with its visible relations and mentions; None if not visible."""
        p = list(validate_principals(principals))
        if not p or not entity_id:
            return None
        params = {"id": entity_id, "p": p}
        with self._db.connection() as conn, conn.transaction():
            ent = conn.execute(_ENTITY_SQL, params).fetchone()
            if ent is None:
                return None
            rels = conn.execute(_REL_SQL, params).fetchall()
            hidden_rels = self._count(conn, _REL_HIDDEN_SQL, params)
            ments = conn.execute(_MENTION_SQL, params).fetchall()
            hidden_ments = self._count(conn, _MENTION_HIDDEN_SQL, params)
            doc_ids = {*ent["source_document_ids"]}
            for r in rels:
                doc_ids.update(r["source_document_ids"])
            docs = conn.execute(_DOCS_SQL, {"ids": sorted(doc_ids), "p": p}).fetchall()
        now = self._clock()
        by_id = {d["id"]: self._source(d, now) for d in docs}

        def sources(ids: Sequence[str]) -> list[GraphSource]:
            # Every id is visible here (checked in SQL); skip defensively if not.
            return [by_id[i] for i in ids if i in by_id]

        return EntityView(
            id=ent["id"],
            type=ent["type"],
            label=ent["label"],
            aliases=list(ent["aliases"]),
            properties=dict(ent["properties"] or {}),
            sources=sources(ent["source_document_ids"]),
            relations=[
                EntityRelation(
                    predicate=r["predicate"],
                    direction=r["direction"],
                    entity=EntitySummary(id=r["id"], type=r["type"], label=r["label"]),
                    sources=sources(r["source_document_ids"]),
                )
                for r in rels
            ],
            mentions=[self._mention(m) for m in ments],
            hidden_relations=hidden_rels,
            hidden_mentions=hidden_ments,
        )

    def visible_counts(self, principals: Sequence[str]) -> tuple[dict[str, int], dict[str, int]]:
        """(visible entities per type, visible relations per predicate)."""
        p = list(validate_principals(principals))
        if not p:
            return {}, {}
        with self._db.connection() as conn, conn.transaction():
            types = conn.execute(_TYPE_COUNTS_SQL, {"p": p}).fetchall()
            preds = conn.execute(_PREDICATE_COUNTS_SQL, {"p": p}).fetchall()
        return (
            {r["type"]: int(r["n"]) for r in types},
            {r["predicate"]: int(r["n"]) for r in preds},
        )

    def _count(self, conn: Any, sql: str, params: dict[str, Any]) -> int | None:
        if not self._report_hidden:
            return None
        row = conn.execute(sql, params).fetchone()
        return int(row["n"]) if row else 0

    def _source(self, d: dict[str, Any], now: datetime) -> GraphSource:
        return GraphSource(
            document_id=d["id"],
            title=d["title"],
            source_id=d["source_id"],
            source_uri=d["uri"],
            freshness=freshness_for(
                d["source_modified_at"], d["ingested_at"], d["stale_after_days"], now
            ),
        )

    @staticmethod
    def _mention(m: dict[str, Any]) -> EntityMention:
        loc = Location.model_validate(m["location"])
        return EntityMention(
            chunk_id=m["chunk_id"],
            excerpt=_excerpt(m["text"], m["match_start"], m["match_end"]),
            citation=Citation(
                source_id=m["source_id"],
                source_uri=m["uri"],
                document_id=m["doc_id"],
                document_title=m["title"],
                location=loc,
                label=citation_label(m["title"], loc),
            ),
        )

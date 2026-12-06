"""Hybrid (vector + keyword) retrieval with permission filtering inside the query.

One SQL statement:

1. ``vec``: nearest chunks by cosine distance (HNSW), restricted to chunks whose
   ACL overlaps the caller's principals.
2. ``kw``: full-text matches (OR of the query's stemmed terms, ranked with
   ``ts_rank_cd``), with the same ACL restriction.
3. ``fused``: reciprocal-rank fusion of both lists.
4. Final select joins document/source metadata and re-checks the ACL
   (defence in depth: a chunk can only appear if it passed the filter twice).

Content the caller may not see is never read into Python, so it cannot leak
through any client built on top of this.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

from open_context.core.config import RetrievalConfig
from open_context.core.interfaces import Embedder
from open_context.core.models import (
    Citation,
    Freshness,
    Location,
    SearchHit,
    SearchResults,
)

_PRINCIPAL_RE = re.compile(r"^(user|group):[a-z0-9][a-z0-9._-]*$")

_SEARCH_SQL = """
WITH
q AS (
    -- OR semantics: natural-language questions rarely contain every term.
    SELECT nullif(
        replace(plainto_tsquery('english', %(query)s)::text, '&', '|'), ''
    )::tsquery AS tsq
),
vec AS (
    SELECT c.id, row_number() OVER (ORDER BY c.embedding <=> %(qvec)s::vector) AS rnk
    FROM chunks c
    WHERE c.acl && %(principals)s::text[]
    ORDER BY c.embedding <=> %(qvec)s::vector
    LIMIT %(candidates)s
),
kw AS (
    SELECT c.id, row_number() OVER (ORDER BY ts_rank_cd(c.tsv, q.tsq) DESC, c.id) AS rnk
    FROM chunks c, q
    WHERE q.tsq IS NOT NULL
      AND c.tsv @@ q.tsq
      AND c.acl && %(principals)s::text[]
    ORDER BY ts_rank_cd(c.tsv, q.tsq) DESC, c.id
    LIMIT %(candidates)s
),
fused AS (
    SELECT id,
           sum(1.0 / (%(rrf_k)s + rnk)) AS score,
           min(vrank) AS vector_rank,
           min(krank) AS keyword_rank
    FROM (
        SELECT id, rnk, rnk AS vrank, NULL::bigint AS krank FROM vec
        UNION ALL
        SELECT id, rnk, NULL::bigint, rnk FROM kw
    ) u
    GROUP BY id
)
SELECT c.id AS chunk_id, c.document_id, c.source_id, c.source_uri, c.text, c.location,
       c.source_modified_at, c.ingested_at,
       d.title AS document_title, s.stale_after_days,
       f.score, f.vector_rank, f.keyword_rank
FROM fused f
JOIN chunks c ON c.id = f.id
JOIN documents d ON d.id = c.document_id
JOIN sources s ON s.id = c.source_id
WHERE c.acl && %(principals)s::text[]
ORDER BY f.score DESC, c.id
LIMIT %(k)s
"""


def _vec_literal(v: Sequence[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


def citation_label(title: str, location: Location) -> str:
    """Human-readable citation: ``<title>, <location>``."""
    path = location.heading_path
    if path and path[0].strip().casefold() == title.strip().casefold():
        path = path[1:]  # the top heading is usually the title itself
    where = location.model_copy(update={"heading_path": path}).describe()
    return title if where == "whole document" else f"{title}, {where}"


def freshness_for(
    source_modified_at: datetime, ingested_at: datetime, stale_after_days: int, now: datetime
) -> Freshness:
    """Compute freshness against the source's staleness threshold."""
    age_days = max(0, (now - source_modified_at).days)
    return Freshness(
        source_modified_at=source_modified_at,
        ingested_at=ingested_at,
        age_days=age_days,
        stale_after_days=stale_after_days,
        is_stale=age_days > stale_after_days,
    )


class HybridRetriever:
    """Postgres hybrid retriever. See module docstring."""

    def __init__(
        self,
        url: str,
        embedder: Embedder,
        config: RetrievalConfig,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._url = url
        self._embedder = embedder
        self._cfg = config
        self._clock = clock

    def search(self, query: str, principals: Sequence[str], k: int) -> SearchResults:
        """See ``Retriever.search``."""
        query = query.strip()
        principals = list(principals)
        for p in principals:
            if not _PRINCIPAL_RE.fullmatch(p):
                raise ValueError(f"invalid principal {p!r}")
        if not query or not principals:
            return SearchResults(query=query, hits=[])
        k = max(1, min(k, self._cfg.max_k))
        params: dict[str, Any] = {
            "query": query,
            "qvec": _vec_literal(self._embedder.embed_query(query)),
            "principals": principals,
            "candidates": max(self._cfg.candidates, k),
            "rrf_k": self._cfg.rrf_k,
            "k": k,
        }
        with psycopg.connect(self._url, row_factory=dict_row) as conn, conn.transaction():
            # Keep scanning the HNSW index until enough rows pass the ACL filter,
            # instead of filtering a fixed top-ef_search set (pgvector >= 0.8).
            conn.execute("SELECT set_config('hnsw.iterative_scan', 'strict_order', true)")
            conn.execute(
                "SELECT set_config('hnsw.ef_search', %s, true)",
                (str(self._cfg.hnsw_ef_search),),
            )
            rows = conn.execute(_SEARCH_SQL, params).fetchall()

        now = self._clock()
        hits = []
        for r in rows:
            loc = Location.model_validate(r["location"])
            hits.append(
                SearchHit(
                    chunk_id=r["chunk_id"],
                    document_id=r["document_id"],
                    text=r["text"],
                    score=float(r["score"]),
                    vector_rank=r["vector_rank"],
                    keyword_rank=r["keyword_rank"],
                    citation=Citation(
                        source_id=r["source_id"],
                        source_uri=r["source_uri"],
                        document_id=r["document_id"],
                        document_title=r["document_title"],
                        location=loc,
                        label=citation_label(r["document_title"], loc),
                    ),
                    freshness=freshness_for(
                        r["source_modified_at"], r["ingested_at"], r["stale_after_days"], now
                    ),
                )
            )
        return SearchResults(query=query, hits=hits)

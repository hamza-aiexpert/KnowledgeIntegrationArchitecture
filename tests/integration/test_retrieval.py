"""Retrieval slice: hybrid search with citations, freshness and in-query ACL filtering."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from conftest import pooled
from open_context.core.config import ChunkingConfig, RetrievalConfig
from open_context.core.connectors.folder import FolderConnector
from open_context.core.embeddings import FakeEmbedder
from open_context.core.identity import IdentityDirectory
from open_context.core.ingest.pipeline import IngestPipeline
from open_context.core.models import Chunk, Document, Location, SourceInfo
from open_context.core.parsers import ParserRegistry
from open_context.core.retrieval.hybrid import HybridRetriever
from open_context.core.store.pg_store import PgStore

pytestmark = pytest.mark.integration
REPO = Path(__file__).resolve().parents[2]
SRC = SourceInfo(id="company-docs", kind="folder", stale_after_days=365)
USERS = IdentityDirectory.from_yaml(REPO / "sample_data" / "users.yaml")


def P(user: str) -> tuple[str, ...]:
    return USERS.resolve(user).principals


@pytest.fixture
def retriever(db_url: str, text_docs: Path) -> HybridRetriever:
    emb = FakeEmbedder(384)
    store = PgStore(db_url, emb.model_id, emb.dim)
    store.ensure_schema()
    IngestPipeline(store, emb, ParserRegistry.default(), ChunkingConfig()).run(
        FolderConnector(SRC.id, text_docs), SRC
    )
    return HybridRetriever(pooled(db_url), emb, RetrievalConfig())


def test_hits_carry_citation_and_freshness(retriever: HybridRetriever) -> None:
    res = retriever.search("rollback previous on-call PagerDuty", P("alice"), 5)
    top = res.hits[0]
    assert top.citation.source_uri.endswith("engineering/deployment_runbook.md")
    assert top.citation.location.heading_path[-1] == "Rollback"
    assert top.citation.label == "Deployment Runbook: Halcyon Atlas, Rollback"
    assert top.citation.source_id == "company-docs"
    f = top.freshness
    assert 19 <= f.age_days <= 21 and not f.is_stale and f.stale_after_days == 365
    assert f.ingested_at > f.source_modified_at
    assert "atlasctl rollback" in top.text


def test_exact_keyword_match_ranks_first(retriever: HybridRetriever) -> None:
    res = retriever.search("TimescaleDB", P("alice"), 3)
    assert res.hits[0].citation.source_uri.endswith("architecture_overview.md")
    assert res.hits[0].keyword_rank == 1


def test_stale_sources_are_flagged(retriever: HybridRetriever) -> None:
    res = retriever.search("business meals reimbursed alcohol", P("bob"), 5)
    expense = [h for h in res.hits if h.citation.source_uri.endswith("expense_policy.md")]
    assert expense and all(h.freshness.is_stale for h in expense)
    assert expense[0].freshness.age_days >= 899
    fresh = retriever.search("guest wifi password reception", P("bob"), 1).hits[0]
    assert fresh.citation.source_uri.endswith("office_handbook.md")
    assert not fresh.freshness.is_stale


def test_acl_is_applied_inside_the_query(retriever: HybridRetriever) -> None:
    # Dave (contractors) asks for HR-only content; it must not come back at all.
    res = retriever.search("salary bands staff engineer annual base", P("dave"), 10)
    assert res.hits, "dave should still get permitted results"
    for h in res.hits:
        assert "/hr/" not in h.citation.source_uri
        assert "OC-CANARY" not in h.text
    # Carol (executives) asked the same question sees the salary bands.
    carol = retriever.search("salary bands staff engineer annual base", P("carol"), 3)
    assert carol.hits[0].citation.source_uri.endswith("hr/salary_bands_2026.md")


def test_no_principals_means_no_results(retriever: HybridRetriever) -> None:
    assert retriever.search("office hours", (), 5).hits == []
    assert retriever.search("office hours", ("group:nobody-has-this",), 5).hits == []
    with pytest.raises(ValueError):
        retriever.search("office hours", ("group:x' OR 1=1 --",), 5)


def test_default_deny_document_is_unreachable(retriever: HybridRetriever) -> None:
    for user in ("alice", "bob", "carol", "dave"):
        for h in retriever.search("unassigned notes no access manifest", P(user), 20).hits:
            assert "legacy/" not in h.citation.source_uri


def test_k_is_clamped(retriever: HybridRetriever) -> None:
    assert len(retriever.search("policy", P("carol"), 10_000).hits) <= RetrievalConfig().max_k
    assert len(retriever.search("policy", P("carol"), 0).hits) == 1


def test_restrictive_acl_keeps_recall_with_hnsw(db_url: str, text_docs: Path) -> None:
    """A caller who can see few chunks still gets k results when the HNSW index is used.

    For a selective ACL the planner normally picks the ACL GIN index and does an
    exact search over permitted rows. To exercise the HNSW path, this test drops
    the GIN index (in its throwaway database) and disables seq scans. 3000 chunks
    visible only to another group crowd the nearest neighbours; without
    iterative index scans HNSW returns ~ef_search rows that are all filtered out.
    """
    emb = FakeEmbedder(384)
    store = PgStore(db_url, emb.model_id, emb.dim)
    store.ensure_schema()
    IngestPipeline(store, emb, ParserRegistry.default(), ChunkingConfig()).run(
        FolderConnector(SRC.id, text_docs), SRC
    )
    now = datetime.now(UTC)
    bulk = SourceInfo(id="bulk", kind="folder", stale_after_days=365)
    store.upsert_source(bulk)
    doc = Document(
        id="bulkdoc",
        source_id="bulk",
        uri="file://bulk/x",
        title="x",
        media_type="text/plain",
        content_hash="h",
        source_modified_at=now,
        ingested_at=now,
        acl=("group:bulk",),
    )
    texts = [f"zzqx filler {i} {i % 7} {i % 13}" for i in range(3000)]
    vecs = emb.embed_documents(texts)
    store.replace_document(
        doc,
        [
            Chunk(
                id=f"b{i}",
                document_id="bulkdoc",
                source_id="bulk",
                source_uri="file://bulk/x",
                ordinal=i,
                text=t,
                content_hash="h",
                location=Location(),
                ingested_at=now,
                source_modified_at=now,
                acl=("group:bulk",),
                embedding=v,
            )
            for i, (t, v) in enumerate(zip(texts, vecs, strict=True))
        ],
    )
    with psycopg.connect(db_url, autocommit=True) as c:
        dbname = c.execute("SELECT current_database()").fetchone()[0]  # type: ignore[index]
        c.execute(f'ALTER DATABASE "{dbname}" SET enable_seqscan = off')
        c.execute("DROP INDEX chunks_acl_gin")
        c.execute("ANALYZE chunks")
    r = HybridRetriever(pooled(db_url), emb, RetrievalConfig(hnsw_ef_search=40))
    # "zzqx filler" is closest to the bulk chunks and matches no keyword dave can see.
    res = r.search("zzqx filler", P("dave"), 5)
    assert len(res.hits) == 5
    assert all(h.vector_rank is not None and h.keyword_rank is None for h in res.hits)
    assert all(h.citation.source_id == "company-docs" for h in res.hits)

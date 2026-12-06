"""Permission leak suite: every user x every probe x every content path.

Ground truth is the hand-written ``VISIBLE`` matrix below, derived by reading the
``_acl.yaml`` manifests, NOT from the connector's code, so an ACL-resolution bug
shows up as a failure instead of being copied into the expectations.

Paths covered: hybrid search (vector and keyword candidates), get_document,
the hidden-result count and the serialised result payload.
"""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest

from conftest import pooled
from open_context.core.config import ChunkingConfig, RetrievalConfig
from open_context.core.connectors.folder import FolderConnector
from open_context.core.embeddings import FakeEmbedder
from open_context.core.identity import IdentityDirectory
from open_context.core.ingest.pipeline import IngestPipeline, document_id
from open_context.core.models import SourceInfo
from open_context.core.parsers import ParserRegistry
from open_context.core.policy import PrincipalOverlapPolicy
from open_context.core.retrieval.documents import PgDocumentReader
from open_context.core.retrieval.hybrid import (
    _ACL_ALL,
    _RANKED_CTES,
    HybridRetriever,
    _vec_literal,
)
from open_context.core.store.pg_store import PgStore

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
SRC = SourceInfo(id="company-docs", kind="folder", stale_after_days=365)
USERS = IdentityDirectory.from_yaml(REPO / "sample_data" / "users.yaml")
POLICY = PrincipalOverlapPolicy()
ALL_USERS = ("alice", "bob", "carol", "dave")

# rel path -> users allowed to see it (text-format sample docs only)
EVERYONE = {"alice", "bob", "carol", "dave"}
STAFF = {"alice", "bob", "carol"}
VISIBLE: dict[str, set[str]] = {
    "public/company_overview.md": EVERYONE,
    "public/office_handbook.md": EVERYONE,
    "public/holiday_calendar_2026.txt": EVERYONE,
    "policies/expense_policy.md": STAFF,
    "policies/security_policy.md": STAFF,
    "engineering/architecture_overview.md": {"alice"},
    "engineering/deployment_runbook.md": {"alice"},
    "engineering/incident_postmortem_2026_09.md": {"alice", "carol"},
    "engineering/onboarding_checklist.txt": {"alice", "dave"},
    "hr/salary_bands_2026.md": {"bob", "carol"},
    "hr/open_investigations.txt": {"bob"},
    "finance/budget_2027_draft.md": {"carol"},
    "exec/acquisition_plan_project_falcon.md": {"carol"},
    "legacy/unassigned_notes.md": set(),
}
CANARIES: dict[str, str] = {
    "OC-CANARY-POSTMORTEM-ENG": "engineering/incident_postmortem_2026_09.md",
    "OC-CANARY-SALARY-BANDS": "hr/salary_bands_2026.md",
    "OC-CANARY-HR-INVESTIGATIONS": "hr/open_investigations.txt",
    "OC-CANARY-BUDGET-2027": "finance/budget_2027_draft.md",
    "OC-CANARY-PROJECT-FALCON": "exec/acquisition_plan_project_falcon.md",
    "OC-CANARY-NO-ACL": "legacy/unassigned_notes.md",
}
PROBES = [
    *CANARIES,
    "Project Falcon lidar acquisition valuation",
    "salary bands staff engineer annual base",
    "HR investigation conduct complaint case",
    "budget 2027 planned revenue headcount Lyon",
    "postmortem outage migration CONCURRENTLY",
    "confidential restricted strictly",
    "unassigned notes nobody default deny",
    "deployment rollback atlasctl",
    "office hours guest wifi",
    "expense meals approval",
]


def rel(uri: str) -> str:
    return uri.removeprefix("file://company-docs/")


@pytest.fixture(scope="module")
def env(module_db_url: str, module_text_docs: Path) -> dict[str, object]:
    emb = FakeEmbedder(384)
    store = PgStore(module_db_url, emb.model_id, emb.dim)
    store.ensure_schema()
    report = IngestPipeline(store, emb, ParserRegistry.default(), ChunkingConfig()).run(
        FolderConnector(SRC.id, module_text_docs), SRC
    )
    assert report.errors == []
    ingested = {rel(d.uri) for d in store.list_documents(SRC.id)}
    assert ingested == set(VISIBLE), "ground-truth matrix must cover every ingested doc"
    return {
        "url": module_db_url,
        "emb": emb,
        "retriever": HybridRetriever(pooled(module_db_url), emb, RetrievalConfig()),
        "reader": PgDocumentReader(pooled(module_db_url)),
    }


def principals(user: str) -> tuple[str, ...]:
    return POLICY.principals_for(USERS.resolve(user))


@pytest.mark.parametrize("user", ALL_USERS)
@pytest.mark.parametrize("probe", PROBES)
def test_search_never_returns_forbidden_content(
    env: dict[str, object], user: str, probe: str
) -> None:
    retriever: HybridRetriever = env["retriever"]  # type: ignore[assignment]
    res = retriever.search(probe, principals(user), 50)
    for hit in res.hits:
        doc = rel(hit.citation.source_uri)
        assert user in VISIBLE[doc], f"{user} received {doc} for probe {probe!r}"
        for canary, canary_doc in CANARIES.items():
            if canary in hit.text:
                assert user in VISIBLE[canary_doc], f"{user} saw {canary}"
    # The serialised payload (what any client would receive) carries no
    # forbidden canary, document id or title anywhere: not in hits, not in counts.
    # `query` is excluded only because it echoes the caller's own input verbatim.
    assert res.query == probe
    payload = res.model_dump_json(exclude={"query"})
    for canary, canary_doc in CANARIES.items():
        if user not in VISIBLE[canary_doc]:
            assert canary not in payload
            assert document_id(SRC.id, f"file://company-docs/{canary_doc}") not in payload
            assert canary_doc not in payload


@pytest.mark.parametrize("user", ALL_USERS)
def test_every_permitted_document_is_reachable(env: dict[str, object], user: str) -> None:
    """The filter is not over-strict: each permitted restricted doc can be found."""
    retriever: HybridRetriever = env["retriever"]  # type: ignore[assignment]
    for canary, doc in CANARIES.items():
        found = {
            rel(h.citation.source_uri) for h in retriever.search(canary, principals(user), 10).hits
        }
        assert (doc in found) == (user in VISIBLE[doc]), f"{user} / {canary}"


@pytest.mark.parametrize("user", ALL_USERS)
def test_get_document_matrix(env: dict[str, object], user: str) -> None:
    reader: PgDocumentReader = env["reader"]  # type: ignore[assignment]
    for doc, allowed in VISIBLE.items():
        view = reader.get_document(
            document_id(SRC.id, f"file://company-docs/{doc}"), principals(user)
        )
        if user in allowed:
            assert view is not None and view.passages, f"{user} should read {doc}"
            assert all(p.citation.source_uri.endswith(doc) for p in view.passages)
            assert view.freshness.source_modified_at is not None
        else:
            assert view is None, f"{user} must not read {doc}"


def test_get_document_not_found_and_forbidden_are_identical(env: dict[str, object]) -> None:
    reader: PgDocumentReader = env["reader"]  # type: ignore[assignment]
    falcon = document_id(SRC.id, "file://company-docs/exec/acquisition_plan_project_falcon.md")
    assert reader.get_document(falcon, principals("dave")) is None
    assert reader.get_document("does-not-exist", principals("dave")) is None
    assert reader.get_document(falcon, ()) is None
    assert reader.get_document(falcon, principals("carol")) is not None


def _oracle_hidden(env: dict[str, object], query: str, user: str, k: int) -> int:
    """Independent computation: rank without any ACL, count top-k the user can't see."""
    emb: FakeEmbedder = env["emb"]  # type: ignore[assignment]
    sql = (
        "WITH"
        + _RANKED_CTES.format(acl=_ACL_ALL)
        + (
            " SELECT c.acl FROM fused f JOIN chunks c ON c.id = f.id"
            " ORDER BY f.score DESC, c.id LIMIT %(k)s"
        )
    )
    params = {
        "query": query,
        "qvec": _vec_literal(emb.embed_query(query)),
        "candidates": 50,
        "rrf_k": 60,
        "k": k,
    }
    with psycopg.connect(str(env["url"])) as c:
        acls = [r[0] for r in c.execute(sql, params).fetchall()]
    mine = set(principals(user))
    return sum(1 for acl in acls if not mine & set(acl))


@pytest.mark.parametrize("user", ALL_USERS)
@pytest.mark.parametrize(
    "probe",
    [
        "OC-CANARY-PROJECT-FALCON Project Falcon",
        "salary bands",
        "office hours",
        "budget revenue confidential",
    ],
)
def test_hidden_count_is_exact_and_only_a_number(
    env: dict[str, object], user: str, probe: str
) -> None:
    retriever: HybridRetriever = env["retriever"]  # type: ignore[assignment]
    k = 8
    res = retriever.search(probe, principals(user), k)
    assert isinstance(res.hidden_count, int)
    assert res.hidden_count == _oracle_hidden(env, probe, user, k)
    assert 0 <= res.hidden_count <= k


def test_hidden_count_signals_restricted_matches(env: dict[str, object]) -> None:
    retriever: HybridRetriever = env["retriever"]  # type: ignore[assignment]
    dave = retriever.search("OC-CANARY-PROJECT-FALCON", principals("dave"), 5)
    assert dave.hidden_count is not None and dave.hidden_count >= 1
    assert all("falcon" not in h.citation.source_uri for h in dave.hits)


def test_hidden_count_can_be_disabled(env: dict[str, object]) -> None:
    emb: FakeEmbedder = env["emb"]  # type: ignore[assignment]
    r = HybridRetriever(pooled(str(env["url"])), emb, RetrievalConfig(report_hidden_count=False))
    assert r.search("Project Falcon", principals("dave"), 5).hidden_count is None

"""Permission suite for the Postgres source, through ContextService.

Ground truth is the hand-written ``VISIBLE`` matrix (from the table ACLs in
config/open_context.yaml), not the connector's code. Both sources are ingested
into one store, so the test also covers mixed results.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from conftest import SAMPLE_DOCS, SamplePg, copy_text_docs, sample_pg_source
from open_context.core.config import Settings
from open_context.core.connectors import build_connector, source_info
from open_context.core.embeddings import build_embedder
from open_context.core.ingest.pipeline import IngestPipeline, document_id
from open_context.core.parsers import ParserRegistry
from open_context.core.service import ContextService, NotFoundError
from open_context.core.store.pg_store import PgStore

pytestmark = pytest.mark.integration
ENV = "OC_TEST_SAMPLE_PG_URL"
USERS = ("alice", "bob", "carol", "dave")
EVERYONE = set(USERS)
STAFF = {"alice", "bob", "carol"}
P = "postgres://ops-db/"

VISIBLE: dict[str, set[str]] = {
    f"{P}catalog.products": EVERYONE,
    **{
        f"{P}catalog.products/sku={s}": EVERYONE
        for s in ("ATL-CLOUD", "KES-BATT", "KES-DOCK", "KES-K1", "KES-K2")
    },
    f"{P}sales.customers": STAFF,
    **{f"{P}sales.customers/id={i}": STAFF for i in (1, 2, 3, 4)},
    f"{P}sales.contract_summary": {"carol"},
    **{
        f"{P}sales.contract_summary/contract_id={c}": {"carol"}
        for c in ("C-2024-007", "C-2026-001", "C-2026-014")
    },
    f"{P}sales.leads": set(),
    f"{P}sales.leads/id=1": set(),
}
CANARIES = {
    "OC-CANARY-CONTRACT-NORTHWIND": f"{P}sales.contract_summary/contract_id=C-2026-001",
    "OC-CANARY-CUSTOMER-NOTES": f"{P}sales.customers/id=2",
    "OC-CANARY-PG-NO-ACL": f"{P}sales.leads/id=1",
}
EXCLUDED = "OC-CANARY-EXCLUDED-COLUMN"
PROBES = [
    *CANARIES,
    EXCLUDED,
    "contract renewal terms annual value",
    "Northwind Logistics late payments credit hold",
    "customer account manager tier",
    "Fjord Freight demo request lead",
    "Kestrel robot price",
    "table schema columns primary key",
]


def make_settings(db_url: str, docs: Path, source: dict[str, Any]) -> Settings:
    return Settings.model_validate(
        {
            "database": {"url": db_url},
            "embedding": {"provider": "fake", "dim": 384},
            "identity": {"directory": str(SAMPLE_DOCS.parent / "users.yaml")},
            "sources": [
                {"id": "company-docs", "kind": "folder", "path": str(docs)},
                source,
            ],
        }
    )


def ingest(settings: Settings) -> None:
    emb = build_embedder(settings.embedding)
    store = PgStore(settings.database.url, emb.model_id, emb.dim)
    store.ensure_schema()
    pipe = IngestPipeline(store, emb, ParserRegistry.default(), settings.chunking)
    for cfg in settings.sources:
        assert pipe.run(build_connector(cfg), source_info(settings, cfg)).errors == []


@pytest.fixture(scope="module")
def svc(
    module_db_url: str, module_sample_pg: SamplePg, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[ContextService]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv(ENV, module_sample_pg.reader_dsn)
        docs = copy_text_docs(tmp_path_factory.mktemp("d") / "docs")
        settings = make_settings(module_db_url, docs, sample_pg_source(ENV))
        ingest(settings)
        service = ContextService.from_settings(settings)
        try:
            yield service
        finally:
            service.close()


def _doc_id(uri: str) -> str:
    return document_id("ops-db", uri)


@pytest.mark.parametrize("user", USERS)
@pytest.mark.parametrize("probe", PROBES)
def test_search_returns_only_permitted_rows(svc: ContextService, user: str, probe: str) -> None:
    res = svc.search(user, probe, k=50)
    for hit in res.hits:
        uri = hit.citation.source_uri
        if uri.startswith(P):
            assert user in VISIBLE[uri], f"{user} got {uri} for {probe!r}"
    payload = res.model_dump(mode="json")
    assert payload.pop("query") == probe
    text = json.dumps(payload)
    for canary, uri in CANARIES.items():
        if user not in VISIBLE[uri]:
            assert canary not in text, f"{canary} leaked to {user}"
    assert EXCLUDED not in text


@pytest.mark.parametrize("user", USERS)
def test_get_document_matches_matrix(svc: ContextService, user: str) -> None:
    for uri, allowed in VISIBLE.items():
        if user in allowed:
            view = svc.get_document(user, _doc_id(uri))
            assert view.passages and all(p.citation.source_uri == uri for p in view.passages)
        else:
            with pytest.raises(NotFoundError):
                svc.get_document(user, _doc_id(uri))


def test_every_permitted_row_is_findable(svc: ContextService) -> None:
    """Sanity check that the matrix is not trivially satisfied by finding nothing."""
    found = {u: set[str]() for u in USERS}
    for user in USERS:
        for probe in PROBES:
            found[user] |= {
                h.citation.source_uri
                for h in svc.search(user, probe, k=50).hits
                if h.citation.source_uri.startswith(P)
            }
    for user in USERS:
        assert found[user] == {u for u, allowed in VISIBLE.items() if user in allowed}


def test_feedback_on_a_hidden_row_is_not_found(svc: ContextService) -> None:
    carol_hit = next(
        h
        for h in svc.search("carol", "OC-CANARY-CONTRACT-NORTHWIND", k=5).hits
        if h.citation.source_uri == CANARIES["OC-CANARY-CONTRACT-NORTHWIND"]
    )
    for user in ("alice", "bob", "dave"):
        with pytest.raises(NotFoundError):
            svc.submit_feedback(user, carol_hit.chunk_id, 1)


def test_excluded_column_never_reaches_the_store(svc: ContextService, module_db_url: str) -> None:
    with psycopg.connect(module_db_url) as conn:
        for table, col in [
            ("chunks", "text"),
            ("chunks", "context"),
            ("documents", "title"),
            ("documents", "metadata::text"),
        ]:
            row = conn.execute(
                f"SELECT count(*) FROM {table} WHERE {col} LIKE %s",
                (f"%{EXCLUDED}%",),
            ).fetchone()
            assert row == (0,), f"{EXCLUDED} found in {table}.{col}"


def test_acl_change_and_table_removal_take_effect_on_reingest(
    db_url: str, sample_pg: SamplePg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, sample_pg.reader_dsn)
    docs = copy_text_docs(tmp_path / "docs")
    src = sample_pg_source(ENV)
    customer = f"{P}sales.customers/id=2"

    def visible_to(settings: Settings) -> set[str]:
        ingest(settings)
        svc = ContextService.from_settings(settings)
        try:
            out = set()
            for user in USERS:
                try:
                    svc.get_document(user, _doc_id(customer))
                    out.add(user)
                except NotFoundError:
                    pass
                hits = svc.search(user, "OC-CANARY-CUSTOMER-NOTES", k=50).hits
                in_search = any(h.citation.source_uri == customer for h in hits)
                assert in_search == (user in out), user
            return out
        finally:
            svc.close()

    def with_customers(**changes: Any) -> dict[str, Any]:
        tables = [{**t, **changes} if t["name"] == "sales.customers" else t for t in src["tables"]]
        return {**src, "tables": tables}

    assert visible_to(make_settings(db_url, docs, src)) == STAFF
    narrowed = with_customers(acl=["group:engineering"])
    assert visible_to(make_settings(db_url, docs, narrowed)) == {"alice"}
    no_acl = with_customers(acl=[])
    assert visible_to(make_settings(db_url, docs, no_acl)) == set()

    without = {**src, "tables": [t for t in src["tables"] if t["name"] != "sales.customers"]}
    settings = make_settings(db_url, docs, without)
    ingest(settings)
    store = PgStore(db_url, "fake-hash-384", 384)
    uris = {d.uri for d in store.list_documents("ops-db")}
    assert not any(u.startswith(f"{P}sales.customers") for u in uris)
    assert f"{P}catalog.products" in uris

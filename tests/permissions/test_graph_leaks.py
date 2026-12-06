"""Permission suite for the knowledge graph, through ContextService and the API.

Ground truth is the hand-written ``VISIBLE`` matrix below (from the table ACLs in
config/open_context.yaml and the derivation rule "visible only if every source
document is readable"), not the builder's or reader's code.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import (
    REPO,
    SamplePg,
    copy_text_docs,
    ingest_all,
    sample_pg_source,
    two_source_settings,
)
from open_context.api.app import create_app
from open_context.core.config import Settings
from open_context.core.graph.builder import GraphBuilder
from open_context.core.models import GraphBuildReport
from open_context.core.ontology import load_ontology
from open_context.core.service import ContextService, NotFoundError

pytestmark = pytest.mark.integration
ENV = "OC_TEST_SAMPLE_PG_URL"
ONTOLOGY = REPO / "config" / "ontology.yaml"
USERS = ("alice", "bob", "carol", "dave")
EVERYONE = set(USERS)
STAFF = {"alice", "bob", "carol"}

VISIBLE: dict[str, set[str]] = {
    **{f"Product:{s}": EVERYONE for s in ("ATL-CLOUD", "KES-BATT", "KES-DOCK", "KES-K1", "KES-K2")},
    **{f"Customer:{i}": STAFF for i in (1, 2, 3, 4)},
    "Person:Priya-Nair": STAFF,
    "Person:Jonas-Weber": STAFF,
    **{f"Contract:{c}": {"carol"} for c in ("C-2024-007", "C-2026-001", "C-2026-014")},
}
RELATIONS: dict[tuple[str, str, str], set[str]] = {
    ("Customer:1", "account_manager", "Person:Priya-Nair"): STAFF,
    ("Customer:2", "account_manager", "Person:Jonas-Weber"): STAFF,
    ("Customer:3", "account_manager", "Person:Priya-Nair"): STAFF,
    ("Customer:4", "account_manager", "Person:Jonas-Weber"): STAFF,
    ("Contract:C-2026-001", "contract_with", "Customer:1"): {"carol"},
    ("Contract:C-2026-014", "contract_with", "Customer:2"): {"carol"},
    ("Contract:C-2024-007", "contract_with", "Customer:3"): {"carol"},
}
# Strings that must reach only the users who may read their source.
SECRETS: dict[str, set[str]] = {
    "OC-CANARY-CONTRACT-NORTHWIND": {"carol"},  # Contract property (renewal_terms)
    "612000": {"carol"},  # contract value
    "Priya Nair": STAFF,  # Person label, from customer rows
    "Northwind Logistics": STAFF,  # Customer label
    "OC-CANARY-PG-NO-ACL": set(),  # unmapped, default-deny table
    "Fjord Freight": set(),
    "OC-CANARY-EXCLUDED-COLUMN": set(),  # never ingested
}
QUERIES = [
    "o",
    "Kestrel",
    "Polder",
    "Brightshelf",
    "Danube",
    "C-20",
    "Priya",
    "Contract",
    "Northwind",
    "Fjord",
]


@pytest.fixture(scope="module")
def graph_settings(
    module_db_url: str, module_sample_pg: SamplePg, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[Settings, GraphBuildReport]]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv(ENV, module_sample_pg.reader_dsn)
        docs = copy_text_docs(tmp_path_factory.mktemp("d") / "docs")
        settings = two_source_settings(module_db_url, docs, sample_pg_source(ENV))
        settings.graph.ontology = ONTOLOGY
        ingest_all(settings)
        report = GraphBuilder(module_db_url, load_ontology(ONTOLOGY, settings)).build()
        yield settings, report


@pytest.fixture(scope="module")
def svc(graph_settings: tuple[Settings, GraphBuildReport]) -> Iterator[ContextService]:
    service = ContextService.from_settings(graph_settings[0])
    try:
        yield service
    finally:
        service.close()


def test_build_report(graph_settings: tuple[Settings, GraphBuildReport]) -> None:
    report = graph_settings[1]
    assert report.issues == []
    assert report.entities == len(VISIBLE)
    assert report.relations == len(RELATIONS)
    assert report.mentions > 0


@pytest.mark.parametrize("user", USERS)
def test_get_entity_matches_matrix(svc: ContextService, user: str) -> None:
    for eid, allowed in VISIBLE.items():
        if user in allowed:
            view = svc.get_entity(user, eid)
            assert view.id == eid and view.sources
        else:
            with pytest.raises(NotFoundError):
                svc.get_entity(user, eid)


@pytest.mark.parametrize("user", USERS)
def test_find_returns_only_visible_entities(svc: ContextService, user: str) -> None:
    found: set[str] = set()
    for q in QUERIES:
        res = svc.find_entities(user, q, k=50)
        ids = {e.id for e in res.entities}
        assert all(user in VISIBLE[i] for i in ids), (user, q, ids)
        found |= ids
        assert isinstance(res.hidden_count, int)
    # Not trivially satisfied: everything the user may see is findable.
    assert found == {i for i, allowed in VISIBLE.items() if user in allowed}


@pytest.mark.parametrize("user", USERS)
def test_relations_match_matrix(svc: ContextService, user: str) -> None:
    seen: set[tuple[str, str, str]] = set()
    for eid, allowed in VISIBLE.items():
        if user not in allowed:
            continue
        view = svc.get_entity(user, eid)
        for r in view.relations:
            triple = (
                (eid, r.predicate, r.entity.id)
                if r.direction == "out"
                else (r.entity.id, r.predicate, eid)
            )
            assert user in RELATIONS[triple], (user, triple)
            assert r.sources, "every relation carries provenance"
            seen.add(triple)
    assert seen == {t for t, allowed in RELATIONS.items() if user in allowed}


def test_hidden_relations_and_mentions_are_counts_only(svc: ContextService) -> None:
    alice = svc.get_entity("alice", "Customer:3")
    assert [r.entity.id for r in alice.relations] == ["Person:Priya-Nair"]
    assert alice.hidden_relations == 1  # the contract, which only finance/executives see
    carol = svc.get_entity("carol", "Customer:3")
    assert {r.entity.id for r in carol.relations} == {"Person:Priya-Nair", "Contract:C-2024-007"}
    assert carol.hidden_relations == 0
    # A product mentioned in a customer row: staff see that mention, the contractor does not.
    dave = svc.get_entity("dave", "Product:KES-K2")
    bob = svc.get_entity("bob", "Product:KES-K2")
    assert {m.chunk_id for m in dave.mentions} < {m.chunk_id for m in bob.mentions}
    assert dave.hidden_mentions >= 1
    assert all("Customer:" not in m.citation.document_title for m in dave.mentions)


@pytest.mark.parametrize("user", USERS)
def test_no_secret_reaches_an_unauthorised_user(svc: ContextService, user: str) -> None:
    payloads = [svc.graph_schema(user).model_dump(mode="json")]
    for q in QUERIES:
        res = svc.find_entities(user, q, k=50).model_dump(mode="json")
        res.pop("query")
        payloads.append(res)
    for eid in VISIBLE:
        with contextlib.suppress(NotFoundError):
            payloads.append(svc.get_entity(user, eid).model_dump(mode="json"))
    text = json.dumps(payloads)
    for secret, allowed in SECRETS.items():
        if user not in allowed:
            assert secret not in text, f"{secret!r} leaked to {user}"
    for eid, allowed in VISIBLE.items():
        if user not in allowed:
            assert eid not in text, f"{eid} leaked to {user}"


def test_schema_lists_only_types_with_visible_entities(svc: ContextService) -> None:
    dave = svc.graph_schema("dave")
    assert [t.name for t in dave.types] == ["Product"] and dave.relations == []
    alice = svc.graph_schema("alice")
    assert {t.name for t in alice.types} == {"Product", "Customer", "Person"}
    assert [r.name for r in alice.relations] == ["account_manager"]
    carol = svc.graph_schema("carol")
    assert {t.name for t in carol.types} == {"Product", "Customer", "Person", "Contract"}
    assert {t.name: t.visible_entities for t in carol.types}["Contract"] == 3


def test_unknown_and_malformed_ids_look_like_forbidden_ones(svc: ContextService) -> None:
    for eid in ("Contract:C-2026-001", "Contract:NOPE", "not an id", "x" * 300):
        with pytest.raises(NotFoundError, match=r"^entity not found$"):
            svc.get_entity("alice", eid)


def test_graph_calls_are_audited(svc: ContextService) -> None:
    svc.find_entities("bob", "Polder", channel="test")
    svc.get_entity("bob", "Customer:3", channel="test")
    with pytest.raises(NotFoundError):
        svc.get_entity("bob", "Contract:C-2024-007", channel="test")
    entries = [e for e in svc.list_audit("bob", 10) if e.channel == "test"]
    by_action = {(e.action, e.status): e for e in entries}
    find = by_action[("find_entities", "ok")]
    assert find.returned_ids == ["Customer:3"] and find.hidden_count == 0
    got = by_action[("get_entity", "ok")]
    assert got.target_id == "Customer:3" and "Customer:3" in got.returned_ids
    assert got.hidden_count == 2  # the contract relation + the contract row's mention
    denied = by_action[("get_entity", "not_found")]
    assert denied.returned_ids == []


def test_api_routes(graph_settings: tuple[Settings, GraphBuildReport]) -> None:
    app = create_app(graph_settings[0])
    with TestClient(app) as http:
        h = {"X-OC-User": "alice"}
        r = http.post("/v1/entities/search", json={"query": "Polder"}, headers=h)
        assert r.status_code == 200 and [e["id"] for e in r.json()["entities"]] == ["Customer:3"]
        body = {"query": "C-2026", "type": "Contract"}
        r = http.post("/v1/entities/search", json=body, headers=h)
        assert r.json()["entities"] == [] and r.json()["hidden_count"] == 2
        assert http.get("/v1/entities/Customer:3", headers=h).json()["hidden_relations"] == 1
        assert http.get("/v1/entities/Contract:C-2026-001", headers=h).status_code == 404
        assert http.get("/v1/graph/schema", headers={"X-OC-User": "dave"}).status_code == 200
        assert http.get("/v1/graph/schema").status_code == 401
        r = http.post("/v1/entities/search", json={"query": "x", "type": "bad type"}, headers=h)
        assert r.status_code == 422


def test_deleted_source_document_hides_its_entity(
    db_url: str, sample_pg: SamplePg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: a graph item whose source document is gone is visible to nobody."""
    import psycopg

    monkeypatch.setenv(ENV, sample_pg.reader_dsn)
    settings = two_source_settings(db_url, copy_text_docs(tmp_path / "docs"), sample_pg_source(ENV))
    settings.graph.ontology = ONTOLOGY
    ingest_all(settings)
    GraphBuilder(db_url, load_ontology(ONTOLOGY, settings)).build()
    service = ContextService.from_settings(settings)
    try:
        assert service.get_entity("carol", "Contract:C-2026-001")
        with psycopg.connect(db_url) as conn:
            conn.execute(
                "DELETE FROM documents WHERE uri = %s",
                ("postgres://ops-db/sales.contract_summary/contract_id=C-2026-001",),
            )
        with pytest.raises(NotFoundError):
            service.get_entity("carol", "Contract:C-2026-001")
        # Its relation is gone for the customer too (counted neither as visible nor hidden
        # content: the relation's own source is missing).
        view = service.get_entity("carol", "Customer:1")
        assert "Contract:C-2026-001" not in {r.entity.id for r in view.relations}
    finally:
        service.close()


def test_rows_that_break_the_ontology_are_skipped(
    db_url: str, sample_pg: SamplePg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    monkeypatch.setenv(ENV, sample_pg.reader_dsn)
    settings = two_source_settings(db_url, copy_text_docs(tmp_path / "docs"), sample_pg_source(ENV))
    ingest_all(settings)
    data = yaml.safe_load(ONTOLOGY.read_text("utf-8"))
    data["types"]["Product"]["properties"]["status"]["enum"] = ["active", "preview"]
    strict = tmp_path / "strict.yaml"
    strict.write_text(yaml.safe_dump(data), "utf-8")
    report = GraphBuilder(db_url, load_ontology(strict, settings)).build()
    assert report.entities == len(VISIBLE) - 1
    assert any("sku=KES-K1" in i and "status" in i for i in report.issues)


MIXED_ONTOLOGY = """
types:
  Customer: {}
  Account: {}
  Party: {}
relations:
  billed_as: {domain: Customer, range: Account}
  party: {domain: Customer, range: Party}
  account_party: {domain: Account, range: Party}
mappings:
  - source: ops-db
    table: sales.customers
    entity: {type: Customer, key: "{id}", label: "{name}"}
    relations:
      # Source: the customer row (staff). Object: an Account built from a contract row
      # (finance/executives). The link must stay hidden from staff without finance.
      - predicate: billed_as
        target: {type: Account, match_label: "{name}"}
      - predicate: party
        target: {type: Party, key: "{name}", label: "{name}"}
  - source: ops-db
    table: sales.contract_summary
    entity: {type: Account, key: "{contract_id}", label: "{customer_name}"}
    relations:
      # The same Party is also built from the contract row: its sources then mix a
      # staff row and a finance row, so only callers who may read both may see it.
      - predicate: account_party
        target: {type: Party, key: "{customer_name}", label: "{customer_name}"}
"""


def test_mixed_acl_derivations_need_every_source(
    db_url: str, sample_pg: SamplePg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Derived items whose sources have different ACLs (the intersection rule)."""
    monkeypatch.setenv(ENV, sample_pg.reader_dsn)
    settings = two_source_settings(db_url, copy_text_docs(tmp_path / "docs"), sample_pg_source(ENV))
    onto_path = tmp_path / "mixed.yaml"
    onto_path.write_text(MIXED_ONTOLOGY, "utf-8")
    settings.graph.ontology = onto_path
    ingest_all(settings)
    report = GraphBuilder(db_url, load_ontology(onto_path, settings)).build()
    # Danube Parts has no contract, so its billed_as link has no object.
    assert report.issues == ["sales.customers id=4: billed_as: no Account 'Danube Parts'"]
    service = ContextService.from_settings(settings)
    try:
        # Relation whose own source is visible to staff but whose object is not.
        alice = service.get_entity("alice", "Customer:1")
        assert {r.predicate for r in alice.relations} <= {"party"}
        assert not any(r.entity.type == "Account" for r in alice.relations)
        assert alice.hidden_relations >= 1
        carol = service.get_entity("carol", "Customer:1")
        assert any(r.predicate == "billed_as" for r in carol.relations)
        # Entity built from a staff row AND a finance row: all-of, not any-of.
        for user in ("alice", "bob"):
            with pytest.raises(NotFoundError):
                service.get_entity(user, "Party:Northwind-Logistics")
        assert service.get_entity("carol", "Party:Northwind-Logistics").sources
        # A Party built only from a staff row stays visible to staff.
        assert service.get_entity("alice", "Party:Danube-Parts")
        text = json.dumps(service.find_entities("alice", "Northwind", k=50).model_dump())
        assert "Party:Northwind-Logistics" not in text and "Account:" not in text
    finally:
        service.close()


def test_hidden_counts_off_reports_none(
    graph_settings: tuple[Settings, GraphBuildReport],
) -> None:
    settings = graph_settings[0]
    quiet = settings.model_copy(
        update={"retrieval": settings.retrieval.model_copy(update={"report_hidden_count": False})}
    )
    service = ContextService.from_settings(quiet)
    try:
        res = service.find_entities("alice", "C-2026", type_name="Contract")
        assert res.entities == [] and res.hidden_count is None
        view = service.get_entity("alice", "Customer:3")
        assert view.hidden_relations is None and view.hidden_mentions is None
    finally:
        service.close()

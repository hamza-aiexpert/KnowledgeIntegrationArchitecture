"""Draft generation against the real sample PostgreSQL schema."""

from __future__ import annotations

import pytest

from conftest import REPO, SamplePg, sample_pg_source
from open_context.core.config import PostgresSourceConfig, Settings, load_settings
from open_context.core.ontology import Ontology
from open_context.core.ontology_draft import (
    diff_with_existing,
    draft_from_settings,
    introspect_source,
)

pytestmark = pytest.mark.integration
CONFIG = REPO / "config" / "open_context.yaml"
ENV = "OC_TEST_DRAFT_PG_URL"


def _settings(dsn_env: str = ENV) -> Settings:
    return Settings.model_validate(
        {
            "database": {"url": "postgresql://unused/opencontext"},
            "embedding": {"provider": "fake", "dim": 384},
            "sources": [sample_pg_source(dsn_env)],
        }
    )


def test_introspection_reads_the_configured_schema(sample_pg: SamplePg) -> None:
    settings = _settings()
    source = settings.source("ops-db")
    assert isinstance(source, PostgresSourceConfig)

    infos, notes = introspect_source(sample_pg.reader_dsn, source, profile=True)
    by_table = {info.table: info for info in infos}

    assert set(by_table) == {
        "catalog.products",
        "sales.customers",
        "sales.contract_summary",
    }
    assert "sales.leads" not in by_table  # configured without an ACL: nobody sees it
    assert any("sales.leads" in note for note in notes)

    products = by_table["catalog.products"]
    assert products.key == ("sku",)
    assert ("sku",) in products.unique_keys
    category = next(c for c in products.columns if c.name == "category")
    assert set(category.enum_values) == {"robot", "accessory", "software"}
    assert products.row_count == 5

    contract = by_table["sales.contract_summary"]
    assert contract.unique_keys == ()  # a view has no unique constraint


def test_draft_from_scratch_validates_and_infers_a_relation(
    sample_pg: SamplePg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, sample_pg.reader_dsn)
    settings = _settings()

    result = draft_from_settings(settings, use_existing=False)

    assert result.tables == 3
    assert set(result.data["types"]) == {"Product", "Customer", "ContractSummary"}
    Ontology.model_validate(result.data).check_sources(settings)

    product = next(m for m in result.data["mappings"] if m["table"] == "catalog.products")
    assert product["entity"]["label"] == "{name}"
    assert product["entity"]["properties"]["category"] == "category"
    assert set(result.data["types"]["Product"]["properties"]["category"]["enum"]) == {
        "robot",
        "accessory",
        "software",
    }

    contract = next(m for m in result.data["mappings"] if m["table"] == "sales.contract_summary")
    assert contract["entity"]["type"] == "ContractSummary"
    assert contract["entity"]["label"] == "Contract {contract_id} ({customer_name})"
    assert contract["relations"] == [
        {
            "predicate": "customer",
            "target": {"type": "Customer", "match_label": "{customer_name}"},
        }
    ]
    assert any("not a unique constraint" in note for note in result.notes)


def test_the_configured_ontology_is_reused_as_a_prior(
    sample_pg: SamplePg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OC_SAMPLE_PG_URL", sample_pg.reader_dsn)
    settings = load_settings(CONFIG)

    result = draft_from_settings(settings, use_existing=True)

    assert result.existing is not None
    assert set(result.data["types"]) == {"Product", "Customer", "Person", "Contract"}
    assert "Lead" not in result.data["types"]  # sales.leads has no ACL

    customer = next(m for m in result.data["mappings"] if m["table"] == "sales.customers")
    assert customer["entity"]["label"] == "{name}"
    assert [r["predicate"] for r in customer["relations"]] == ["account_manager"]

    contract = next(m for m in result.data["mappings"] if m["table"] == "sales.contract_summary")
    assert contract["entity"]["type"] == "Contract"
    assert contract["entity"]["label"] == "Contract {contract_id}"
    assert [r["predicate"] for r in contract["relations"]] == ["contract_with"]
    assert diff_with_existing(result.existing, result.data) == []

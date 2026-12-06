"""Ontology loading, validation against the source config, and value conversion."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from open_context.core.config import load_settings
from open_context.core.ontology import (
    Ontology,
    OntologyError,
    PropertyDef,
    convert_value,
    entity_id,
    load_ontology,
    render_template,
)

REPO = Path(__file__).resolve().parents[2]
ONTOLOGY = REPO / "config" / "ontology.yaml"
CONFIG = REPO / "config" / "open_context.yaml"


def _sample() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(ONTOLOGY.read_text("utf-8"))
    return data


def test_sample_ontology_loads_and_matches_the_sample_config() -> None:
    settings = load_settings(CONFIG)
    assert settings.graph.ontology == ONTOLOGY.resolve()
    onto = load_ontology(ONTOLOGY, settings)
    assert set(onto.types) == {"Product", "Customer", "Person", "Contract"}
    assert onto.relations["contract_with"].cardinality == "one"


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda o: o["relations"]["contract_with"].update(range="Supplier"), "unknown type"),
        (lambda o: o["mappings"][0]["entity"].update(type="Robot"), "unknown type 'Robot'"),
        (
            lambda o: o["mappings"][0]["entity"]["properties"].update(colour="name"),
            "no property 'colour'",
        ),
        (
            lambda o: o["mappings"][2]["entity"]["properties"].pop("end_date"),
            "required property 'end_date'",
        ),
        (
            lambda o: o["mappings"][1]["relations"][0].update(predicate="contract_with"),
            "needs subject Contract",
        ),
        (lambda o: o["mappings"].append(o["mappings"][0]), "mapped twice"),
        (lambda o: o["mentions"]["types"].append("Robot"), "mentions: unknown type"),
    ],
)
def test_inconsistent_ontologies_are_rejected(mutate: Any, message: str) -> None:
    data = _sample()
    mutate(data)
    with pytest.raises(ValueError, match=message):
        Ontology.model_validate(data)


def test_target_needs_key_and_label_or_match_label() -> None:
    data = _sample()
    data["mappings"][2]["relations"][0]["target"] = {"type": "Customer", "key": "{x}"}
    with pytest.raises(ValueError, match="key \\+ label, or match_label"):
        Ontology.model_validate(data)


def test_mapping_a_column_that_is_not_ingested_fails(tmp_path: Path) -> None:
    data = _sample()
    # internal_risk_notes exists in the table but is deliberately not ingested.
    data["mappings"][1]["entity"]["properties"]["region"] = "internal_risk_notes"
    path = tmp_path / "onto.yaml"
    path.write_text(yaml.safe_dump(data), "utf-8")
    with pytest.raises(OntologyError, match="columns not ingested: \\['internal_risk_notes'\\]"):
        load_ontology(path, load_settings(CONFIG))


def test_mapping_an_unknown_table_or_source_fails(tmp_path: Path) -> None:
    data = _sample()
    data["mappings"][0]["table"] = "catalog.suppliers"
    data["mappings"][1]["source"] = "crm"
    path = tmp_path / "onto.yaml"
    path.write_text(yaml.safe_dump(data), "utf-8")
    with pytest.raises(OntologyError) as exc:
        load_ontology(path, load_settings(CONFIG))
    assert "table is not configured" in str(exc.value)
    assert "unknown source" in str(exc.value)


def test_unreadable_ontology_error_names_only_the_file(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("types: [unclosed", "utf-8")
    with pytest.raises(OntologyError, match=r"cannot read ontology broken\.yaml"):
        load_ontology(path)


@pytest.mark.parametrize(
    ("raw", "prop", "expected"),
    [
        ("18500.00", PropertyDef(datatype="number"), 18500.0),
        ("42", PropertyDef(datatype="integer"), 42),
        ("2027-01-05", PropertyDef(datatype="date"), "2027-01-05"),
        ("2026-11-06T10:00:00+00:00", PropertyDef(datatype="date"), "2026-11-06"),
        ("yes", PropertyDef(datatype="boolean"), True),
        ("gold", PropertyDef(enum=["standard", "gold"]), "gold"),
    ],
)
def test_convert_value(raw: str, prop: PropertyDef, expected: object) -> None:
    assert convert_value(raw, prop) == expected


@pytest.mark.parametrize(
    ("raw", "prop"),
    [
        ("lots", PropertyDef(datatype="number")),
        ("1.5", PropertyDef(datatype="integer")),
        ("next month", PropertyDef(datatype="date")),
        ("maybe", PropertyDef(datatype="boolean")),
        ("diamond", PropertyDef(enum=["standard", "gold"])),
    ],
)
def test_convert_value_rejects_bad_values(raw: str, prop: PropertyDef) -> None:
    with pytest.raises(ValueError):
        convert_value(raw, prop)


def test_templates_and_ids() -> None:
    values = {"contract_id": "C-2026-001", "name": "Priya Nair", "empty": " "}
    assert render_template("Contract {contract_id}", values) == "Contract C-2026-001"
    assert render_template("{missing}", values) is None
    assert render_template("{empty}", values) is None
    assert entity_id("Person", "Priya Nair") == "Person:Priya-Nair"
    assert entity_id("Contract", "C-2026-001") == "Contract:C-2026-001"
    assert entity_id("Customer", "a/b?c") == "Customer:a-b-c"
    with pytest.raises(ValueError):
        entity_id("Person", "///")

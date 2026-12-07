"""Tests for the optional OWL/Turtle exchange (TrustGraph integration, D53)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from open_context.core.ontology import Ontology
from open_context.core.ontology_owl import (
    OwlError,
    OwlRelation,
    OwlSchema,
    OwlType,
    from_turtle,
    merge_into_draft,
    to_turtle,
)


def _ontology() -> Ontology:
    return Ontology.model_validate(
        {
            "types": {
                "Product": {
                    "description": "A product.",
                    "properties": {
                        "sku": {"datatype": "string", "required": True},
                        "price": {"datatype": "number"},
                        "status": {
                            "datatype": "string",
                            "enum": ["active", "retired"],
                        },
                    },
                },
                "Customer": {
                    "description": "A buyer.",
                    "properties": {"industry": {"datatype": "string"}},
                },
                "Person": {"description": "A person."},
                "Contract": {
                    "description": "An agreement.",
                    "properties": {
                        "value": {"datatype": "number", "required": True},
                        "start": {"datatype": "date", "required": True},
                    },
                },
            },
            "relations": {
                "account_manager": {
                    "description": "Manages the account.",
                    "domain": "Customer",
                    "range": "Person",
                    "cardinality": "one",
                },
                "contract_with": {
                    "description": "Signed by.",
                    "domain": "Contract",
                    "range": "Customer",
                    "cardinality": "one",
                },
            },
            "mappings": [
                {
                    "source": "db",
                    "table": "catalog.products",
                    "entity": {
                        "type": "Product",
                        "key": "{sku}",
                        "label": "{sku}",
                        "properties": {"sku": "sku", "price": "price", "status": "status"},
                    },
                },
                {
                    "source": "db",
                    "table": "sales.customers",
                    "entity": {
                        "type": "Customer",
                        "key": "{id}",
                        "label": "{name}",
                        "properties": {"industry": "industry"},
                    },
                    "relations": [
                        {
                            "predicate": "account_manager",
                            "target": {
                                "type": "Person",
                                "key": "{manager}",
                                "label": "{manager}",
                            },
                        }
                    ],
                },
                {
                    "source": "db",
                    "table": "sales.contracts",
                    "entity": {
                        "type": "Contract",
                        "key": "{id}",
                        "label": "Contract {id}",
                        "properties": {"value": "value", "start": "start"},
                    },
                    "relations": [
                        {
                            "predicate": "contract_with",
                            "target": {"type": "Customer", "match_label": "{customer}"},
                        }
                    ],
                },
            ],
            "mentions": {"types": ["Product", "Customer"]},
        }
    )


def _draft() -> dict[str, object]:
    return _ontology().model_dump(mode="json")


def _turtle() -> str:
    return to_turtle(_ontology())


def test_export_round_trips_the_vocabulary() -> None:
    schema = from_turtle(_turtle())

    assert schema.notes == ()
    products = next(t for t in schema.types if t.name == "Product")
    assert products.table == "catalog.products"
    assert products.description == "A product."
    sku = next(p for p in products.properties if p.name == "sku")
    assert sku.required is True
    assert sku.column == "sku"
    status = next(p for p in products.properties if p.name == "status")
    assert status.values == ("active", "retired")

    manager = next(r for r in schema.relations if r.name == "account_manager")
    assert (manager.domain, manager.range) == ("Customer", "Person")
    assert manager.cardinality == "one"
    assert manager.table == "sales.customers"
    assert manager.target == "{manager}"


def test_round_trip_preserves_datatypes_and_required_flags() -> None:
    schema = from_turtle(_turtle())

    contract = next(t for t in schema.types if t.name == "Contract")
    value = next(p for p in contract.properties if p.name == "value")
    start = next(p for p in contract.properties if p.name == "start")
    assert (value.datatype, value.required) == ("number", True)
    assert (start.datatype, start.required) == ("date", True)


def test_merge_renames_a_type_by_its_table_and_a_property_by_its_column() -> None:
    text = (
        _turtle()
        .replace("oc:Product", "oc:Device")
        .replace('rdfs:label "Product"', 'rdfs:label "Device"')
        .replace("oc:price", "oc:price_eur")
        .replace('rdfs:label "price"', 'rdfs:label "price_eur"')
    )
    schema = from_turtle(text)

    merged, notes = merge_into_draft(_draft(), schema)

    assert "Device" in merged["types"]
    assert "Product" not in merged["types"]
    product_mapping = next(m for m in merged["mappings"] if m["table"] == "catalog.products")
    assert product_mapping["entity"]["type"] == "Device"
    assert product_mapping["entity"]["properties"]["price_eur"] == "price"
    assert "price_eur" in merged["types"]["Device"]["properties"]
    assert "price" not in merged["types"]["Device"]["properties"]
    assert merged["mentions"]["types"] == ["Device", "Customer"]
    assert "OWL renamed type Product to Device" in notes
    assert "OWL renamed property Device.price to price_eur" in notes


def test_merge_renames_a_relation_by_its_mapping() -> None:
    text = (
        _turtle()
        .replace("oc:account_manager", "oc:manages")
        .replace('rdfs:label "account_manager"', 'rdfs:label "manages"')
    )
    schema = from_turtle(text)

    merged, notes = merge_into_draft(_draft(), schema)

    assert "manages" in merged["relations"]
    assert "account_manager" not in merged["relations"]
    customers = next(m for m in merged["mappings"] if m["table"] == "sales.customers")
    assert customers["relations"][0]["predicate"] == "manages"
    assert "OWL renamed relation account_manager to manages" in notes


def test_merge_applies_descriptions_required_enums_and_cardinality() -> None:
    text = _turtle().replace('rdfs:comment "A buyer."', 'rdfs:comment "A company that buys."')
    text = text.replace(
        "oc:contract_with a owl:ObjectProperty, owl:FunctionalProperty ;",
        "oc:contract_with a owl:ObjectProperty ;",
    )
    text += (
        "\noc:Customer rdfs:subClassOf [ a owl:Restriction ; "
        "owl:onProperty oc:industry ; owl:minCardinality 1 ] .\n"
        'oc:industry oc:allowedValues "tech" .\n'
    )
    schema = from_turtle(text)

    merged, _ = merge_into_draft(_draft(), schema)

    assert merged["types"]["Customer"]["description"] == "A company that buys."
    industry = merged["types"]["Customer"]["properties"]["industry"]
    assert industry["required"] is True
    assert industry["enum"] == ["tech"]
    assert merged["relations"]["contract_with"]["cardinality"] == "many"


def test_merge_ignores_a_class_without_a_table_mapping() -> None:
    text = _turtle() + (
        '\noc:Invoice a owl:Class ; rdfs:label "Invoice" ; rdfs:comment "Sent to a customer." .\n'
    )
    schema = from_turtle(text)

    merged, notes = merge_into_draft(_draft(), schema)

    assert "Invoice" not in merged["types"]
    assert any("class Invoice has no table mapping" in note for note in notes)


def test_merge_ignores_a_relation_without_a_mapping() -> None:
    text = _turtle() + (
        "\noc:owns a owl:ObjectProperty ; rdfs:domain oc:Customer ; rdfs:range oc:Person .\n"
    )
    schema = from_turtle(text)

    merged, notes = merge_into_draft(_draft(), schema)

    assert "owns" not in merged["relations"]
    assert any("relation owns has no mapping" in note for note in notes)


def test_merge_keeps_the_old_domain_when_owl_names_an_unknown_type() -> None:
    text = _turtle().replace(
        "rdfs:domain oc:Customer ;\n    rdfs:range oc:Person",
        "rdfs:domain oc:Unknown ;\n    rdfs:range oc:Person",
    )
    schema = from_turtle(text)

    merged, notes = merge_into_draft(_draft(), schema)

    assert merged["relations"]["account_manager"]["domain"] == "Customer"
    assert any("domain Unknown is unknown" in note for note in notes)


def test_merge_reports_a_colliding_type_rename() -> None:
    schema = OwlSchema(types=(OwlType(name="Product", table="sales.customers"),))

    merged, notes = merge_into_draft(_draft(), schema)

    assert "Customer" in merged["types"]
    assert any("type rename Customer -> Product collides" in note for note in notes)


def test_merge_reports_a_colliding_relation_rename() -> None:
    schema = OwlSchema(
        relations=(
            OwlRelation(
                name="contract_with",
                domain="Customer",
                range="Person",
                cardinality="one",
                table="sales.customers",
                target="{manager}",
            ),
        )
    )

    merged, notes = merge_into_draft(_draft(), schema)

    assert "account_manager" in merged["relations"]
    assert any(
        "relation rename account_manager -> contract_with collides" in note for note in notes
    )


def test_turtle_strings_are_escaped_and_read_back() -> None:
    ontology = Ontology.model_validate(
        {
            "types": {
                "Note": {
                    "description": 'Says "hello" and\\or\nnext line',
                    "properties": {},
                }
            },
            "mappings": [],
        }
    )

    schema = from_turtle(to_turtle(ontology))

    note = next(t for t in schema.types if t.name == "Note")
    assert note.description == 'Says "hello" and\\or next line'


def test_export_can_read_a_candidate_file(tmp_path: Path) -> None:
    from open_context.cli import cmd_ontology_export
    from open_context.core.config import Settings

    settings = Settings.model_validate(
        {
            "database": {"url": "postgresql://unused/opencontext"},
            "embedding": {"provider": "fake", "dim": 384},
            "graph": {"ontology": None},
        }
    )
    candidate = tmp_path / "ontology.next.yaml"
    candidate.write_text(
        "types:\n  Device:\n    description: A device we sell.\n", encoding="utf-8"
    )
    out = tmp_path / "ontology.next.owl"

    assert cmd_ontology_export(settings, out, to_stdout=False, source=candidate) == 0

    text = out.read_text(encoding="utf-8")
    assert "oc:Device a owl:Class" in text
    assert 'rdfs:comment "A device we sell."' in text


def test_import_needs_the_optional_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "rdflib", None)

    with pytest.raises(OwlError, match="extra trustgraph"):
        from_turtle(_turtle())

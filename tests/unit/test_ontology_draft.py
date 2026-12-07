"""Ontology drafts from introspected table metadata (no database needed)."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_context.core.config import Settings
from open_context.core.llm import LLMError
from open_context.core.ontology import Ontology
from open_context.core.ontology_draft import (
    ColumnInfo,
    DraftResult,
    ForeignKeyInfo,
    OntologyDraftError,
    TableInfo,
    _datatype,
    apply_llm_suggestions,
    generate_ontology,
    render_draft,
    write_draft,
)


def _settings() -> Settings:
    return Settings.model_validate(
        {
            "database": {"url": "postgresql://unused/opencontext"},
            "embedding": {"provider": "fake", "dim": 384},
            "sources": [
                {
                    "kind": "postgres",
                    "id": "db",
                    "dsn_env": "TEST_DSN",
                    "tables": [
                        {
                            "name": "catalog.products",
                            "key": ["sku"],
                            "columns": [
                                "name",
                                "category",
                                "status",
                                "list_price_eur",
                                "description",
                                "updated_at",
                            ],
                        },
                        {
                            "name": "sales.customers",
                            "key": ["id"],
                            "columns": ["name", "tier", "region"],
                        },
                        {
                            "name": "sales.orders",
                            "key": ["id"],
                            "columns": ["customer_id", "customer_name", "total", "ordered_at"],
                        },
                    ],
                }
            ],
        }
    )


def _col(
    name: str,
    pg_type: str,
    datatype: str | None,
    nullable: bool = True,
    enum_values: tuple[str, ...] = (),
) -> ColumnInfo:
    return ColumnInfo(
        name=name,
        pg_type=pg_type,
        datatype=datatype,
        nullable=nullable,
        enum_values=enum_values,
    )


def _products() -> TableInfo:
    return TableInfo(
        source="db",
        table="catalog.products",
        key=("sku",),
        modified_column="updated_at",
        where_columns=(),
        columns=(
            _col("sku", "text", "string", False),
            _col("name", "text", "string", False),
            _col(
                "category",
                "text",
                "string",
                False,
                ("robot", "accessory", "software"),
            ),
            _col(
                "status",
                "text",
                "string",
                False,
                ("active", "discontinued", "preview"),
            ),
            _col("list_price_eur", "numeric(10,2)", "number"),
            _col("description", "text", "string"),
            _col("updated_at", "timestamp with time zone", "date", False),
        ),
        fks=(),
        unique_keys=(("sku",),),
        row_count=5,
    )


def _customers() -> TableInfo:
    return TableInfo(
        source="db",
        table="sales.customers",
        key=("id",),
        modified_column=None,
        where_columns=(),
        columns=(
            _col("id", "integer", "integer", False),
            _col("name", "text", "string", False),
            _col("tier", "text", "string", True, ("standard", "gold", "platinum")),
            _col("region", "text", "string"),
        ),
        fks=(),
        unique_keys=(("id",),),
        row_count=4,
    )


def _orders(fks: tuple[ForeignKeyInfo, ...], *, include_customer_id: bool = True) -> TableInfo:
    columns = [_col("id", "integer", "integer", False)]
    if include_customer_id:
        columns.append(_col("customer_id", "integer", "integer", False))
    columns.extend(
        [
            _col("customer_name", "text", "string"),
            _col("total", "numeric(10,2)", "number", False),
            _col("ordered_at", "timestamp with time zone", "date", False),
        ]
    )
    return TableInfo(
        source="db",
        table="sales.orders",
        key=("id",),
        modified_column="ordered_at",
        where_columns=(),
        columns=tuple(columns),
        fks=fks,
        unique_keys=(("id",),),
        row_count=10,
    )


def test_draft_from_scratch_creates_types_properties_and_a_foreign_key_relation() -> None:
    settings = _settings()
    fk = ForeignKeyInfo(
        name="orders_customer_id_fkey",
        columns=("customer_id",),
        ref_table="sales.customers",
        ref_columns=("id",),
    )
    data, _ = generate_ontology(settings, [_products(), _customers(), _orders((fk,))])
    ont = Ontology.model_validate(data)
    ont.check_sources(settings)

    assert set(data["types"]) == {"Product", "Customer", "Order"}

    product = next(m for m in data["mappings"] if m["table"] == "catalog.products")
    assert product["entity"] == {
        "type": "Product",
        "key": "{sku}",
        "label": "{name}",
        "aliases": ["{sku}"],
        "properties": {
            "sku": "sku",
            "category": "category",
            "status": "status",
            "list_price_eur": "list_price_eur",
        },
    }
    assert data["types"]["Product"]["properties"]["category"]["enum"] == [
        "robot",
        "accessory",
        "software",
    ]

    customer = next(m for m in data["mappings"] if m["table"] == "sales.customers")
    assert customer["entity"]["label"] == "{name}"
    assert set(customer["entity"]["properties"]) == {"tier", "region"}

    order = next(m for m in data["mappings"] if m["table"] == "sales.orders")
    assert order["entity"]["properties"] == {"total": "total"}
    assert order["relations"] == [
        {
            "predicate": "customer",
            "target": {"type": "Customer", "key": "{customer_id}", "label": "{customer_id}"},
        }
    ]
    assert data["relations"]["customer"] == {
        "domain": "Order",
        "range": "Customer",
        "description": (
            "Inferred from foreign key sales.orders.(customer_id) -> sales.customers.(id)."
        ),
        "cardinality": "one",
    }


def test_a_label_column_infers_a_match_label_relation() -> None:
    settings = _settings()
    data, _ = generate_ontology(settings, [_customers(), _orders((), include_customer_id=False)])

    order = next(m for m in data["mappings"] if m["table"] == "sales.orders")
    assert order["relations"] == [
        {
            "predicate": "customer",
            "target": {"type": "Customer", "match_label": "{customer_name}"},
        }
    ]
    assert data["relations"]["customer"]["domain"] == "Order"
    assert data["relations"]["customer"]["range"] == "Customer"


def test_existing_names_and_relations_are_reused_as_a_prior() -> None:
    settings = _settings()
    existing = Ontology.model_validate(
        {
            "types": {"Product": {"properties": {"sku": {"datatype": "string", "required": True}}}},
            "mappings": [
                {
                    "source": "db",
                    "table": "catalog.products",
                    "entity": {
                        "type": "Product",
                        "key": "{sku}",
                        "label": "{name}",
                        "aliases": ["{sku}"],
                        "properties": {"sku": "sku"},
                    },
                }
            ],
        }
    )
    data, _ = generate_ontology(
        settings, [_products(), _customers(), _orders(())], existing=existing
    )

    product = next(m for m in data["mappings"] if m["table"] == "catalog.products")
    assert product["entity"]["label"] == "{name}"
    assert product["entity"]["properties"]["sku"] == "sku"
    assert product["entity"]["properties"]["category"] == "category"


def test_type_names_are_unique_across_schemas() -> None:
    settings = Settings.model_validate(
        {
            "database": {"url": "postgresql://unused/opencontext"},
            "embedding": {"provider": "fake", "dim": 384},
            "sources": [
                {
                    "kind": "postgres",
                    "id": "db",
                    "dsn_env": "TEST_DSN",
                    "tables": [
                        {"name": "a.users", "key": ["id"], "columns": ["name"]},
                        {"name": "b.users", "key": ["id"], "columns": ["name"]},
                    ],
                }
            ],
        }
    )

    def users(table: str) -> TableInfo:
        return TableInfo(
            source="db",
            table=table,
            key=("id",),
            modified_column=None,
            where_columns=(),
            columns=(
                _col("id", "integer", "integer", False),
                _col("name", "text", "string", False),
            ),
            fks=(),
            unique_keys=(("id",),),
        )

    data, _ = generate_ontology(settings, [users("a.users"), users("b.users")])
    assert set(data["types"]) == {"User", "BUser"}
    Ontology.model_validate(data).check_sources(settings)


@pytest.mark.parametrize(
    ("pg_type", "expected"),
    [
        ("text", "string"),
        ("character varying(255)", "string"),
        ("numeric(12,2)", "number"),
        ("double precision", "number"),
        ("integer", "integer"),
        ("boolean", "boolean"),
        ("date", "date"),
        ("timestamp with time zone", "date"),
        ("jsonb", None),
        ("text[]", None),
    ],
)
def test_datatype_mapping(pg_type: str, expected: str | None) -> None:
    assert _datatype(pg_type) == expected


def test_render_draft_has_a_review_header() -> None:
    settings = _settings()
    data, _ = generate_ontology(settings, [_products(), _customers(), _orders(())])
    text = render_draft(data)
    assert text.startswith("# Generated by `oc ontology draft`")
    assert "mappings:" in text
    assert "Product" in text


def test_write_draft_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    settings = _settings()
    data, _ = generate_ontology(settings, [_customers()])
    result = DraftResult(
        data=data,
        notes=[],
        sources=["db"],
        tables=1,
        yaml_text=render_draft(data),
    )
    path = tmp_path / "ontology.draft.yaml"

    assert write_draft(result, path) == path
    with pytest.raises(OntologyDraftError, match="--force"):
        write_draft(result, path)
    assert write_draft(result, path, force=True) == path


class _FakeLLM:
    model_id = "ollama:test"

    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.prompts: list[tuple[str, str]] = []

    def complete(self, system: str, user: str) -> str:
        self.prompts.append((system, user))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _order_fk() -> ForeignKeyInfo:
    return ForeignKeyInfo(
        name="orders_customer_id_fkey",
        columns=("customer_id",),
        ref_table="sales.customers",
        ref_columns=("id",),
    )


def test_llm_review_renames_types_properties_and_relations() -> None:
    settings = _settings()
    data, _ = generate_ontology(settings, [_products(), _customers(), _orders((_order_fk(),))])
    llm = _FakeLLM(
        """
        {
          "types": {
            "Product": {
              "name": "Device",
              "description": "A catalogue item that can be sold.",
              "properties": {
                "list_price_eur": {
                  "name": "price_eur",
                  "description": "Current list price in euros."
                }
              }
            },
            "Customer": {"name": "Client", "description": "An organisation that buys devices."},
            "Order": {"name": "Purchase"}
          },
          "relations": {
            "customer": {
              "name": "placed_by",
              "description": "The customer who placed the purchase."
            }
          }
        }
        """
    )

    reviewed, notes = apply_llm_suggestions(
        data, [_products(), _customers(), _orders((_order_fk(),))], llm
    )

    assert set(reviewed["types"]) == {"Device", "Client", "Purchase"}
    assert reviewed["types"]["Device"]["description"] == "A catalogue item that can be sold."
    assert "price_eur" in reviewed["types"]["Device"]["properties"]
    assert "list_price_eur" not in reviewed["types"]["Device"]["properties"]
    assert reviewed["types"]["Client"]["description"] == ("An organisation that buys devices.")

    product = next(m for m in reviewed["mappings"] if m["table"] == "catalog.products")
    assert product["entity"]["type"] == "Device"
    assert product["entity"]["properties"]["price_eur"] == "list_price_eur"

    order = next(m for m in reviewed["mappings"] if m["table"] == "sales.orders")
    assert order["entity"]["type"] == "Purchase"
    assert order["relations"][0]["predicate"] == "placed_by"
    assert order["relations"][0]["target"]["type"] == "Client"

    assert reviewed["relations"]["placed_by"] == {
        "domain": "Purchase",
        "range": "Client",
        "description": "The customer who placed the purchase.",
        "cardinality": "one",
    }
    assert set(reviewed["mentions"]["types"]) == {"Device", "Client", "Purchase"}

    reviewed_ontology = Ontology.model_validate(reviewed)
    reviewed_ontology.check_sources(settings)

    joined = "\n".join(notes)
    assert "renamed type Product to Device" in joined
    assert "renamed type Customer to Client" in joined
    assert "renamed property Device.list_price_eur to price_eur" in joined
    assert "renamed relation customer to placed_by" in joined
    assert "wrote 4 description(s)" in joined


def test_llm_review_drops_unknown_entries_and_collisions() -> None:
    settings = _settings()
    data, _ = generate_ontology(settings, [_products(), _customers(), _orders(())])
    llm = _FakeLLM(
        """
        {
          "types": {
            "Missing": {"name": "Invented"},
            "Product": {"name": "Customer"},
            "Customer": {
              "name": "1bad",
              "properties": {
                "tier": {"name": "region"},
                "not_a_property": {"name": "x"}
              }
            }
          },
          "relations": {"missing_relation": {"name": "other"}}
        }
        """
    )

    reviewed, notes = apply_llm_suggestions(data, [_products(), _customers(), _orders(())], llm)

    assert set(reviewed["types"]) == set(data["types"])
    assert set(reviewed["relations"]) == set(data["relations"])
    assert "unknown type 'Missing' ignored" in "\n".join(notes)
    assert "type rename Product -> Customer collides; ignored" in "\n".join(notes)
    assert "invalid type name '1bad' ignored" in "\n".join(notes)
    assert "property rename Customer.tier -> region collides; ignored" in "\n".join(notes)
    assert "unknown property Customer.not_a_property ignored" in "\n".join(notes)
    assert "unknown relation 'missing_relation' ignored" in "\n".join(notes)
    Ontology.model_validate(reviewed).check_sources(settings)


def test_llm_review_accepts_fenced_json() -> None:
    settings = _settings()
    data, _ = generate_ontology(settings, [_customers()])
    llm = _FakeLLM('```json\n{"types": {"Customer": {"description": "A buyer."}}}\n```')

    reviewed, notes = apply_llm_suggestions(data, [_customers()], llm)

    assert reviewed["types"]["Customer"]["description"] == "A buyer."
    assert "LLM wrote 1 description(s)" in notes


def test_llm_review_keeps_the_draft_when_the_reply_is_not_json() -> None:
    settings = _settings()
    data, _ = generate_ontology(settings, [_customers()])
    llm = _FakeLLM("I think the Customer type is fine as it is.")

    reviewed, notes = apply_llm_suggestions(data, [_customers()], llm)

    assert reviewed == data
    assert any("not JSON" in note for note in notes)
    Ontology.model_validate(reviewed).check_sources(settings)


def test_llm_review_surfaces_a_safe_error_when_the_server_fails() -> None:
    settings = _settings()
    data, _ = generate_ontology(settings, [_customers()])
    llm = _FakeLLM(LLMError("the LLM server at http://127.0.0.1:11434 is not reachable"))

    with pytest.raises(OntologyDraftError, match="LLM suggestion failed: the LLM server"):
        apply_llm_suggestions(data, [_customers()], llm)


def test_llm_review_prompt_contains_schema_but_no_rows() -> None:
    settings = _settings()
    data, _ = generate_ontology(settings, [_products()])
    llm = _FakeLLM('{"types": {}}')

    apply_llm_suggestions(data, [_products()], llm)

    system, user = llm.prompts[0]
    assert "never add" in system.lower()
    assert "catalog.products" in user
    assert "list_price_eur" in user
    assert "Kestrel K2" not in user

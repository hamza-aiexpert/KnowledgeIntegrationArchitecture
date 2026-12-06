"""Postgres source config validation and row rendering (no database needed)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from open_context.core.config import (
    PgTableConfig,
    PostgresSourceConfig,
    Settings,
    load_settings,
)
from open_context.core.connectors import build_connector
from open_context.core.connectors.postgres import (
    PostgresSourceError,
    render_row,
    render_title,
    render_value,
    row_key,
)

REPO = Path(__file__).resolve().parents[2]


def table(**kw: Any) -> PgTableConfig:
    base: dict[str, Any] = {"name": "sales.customers", "key": ["id"], "columns": ["name"]}
    return PgTableConfig.model_validate({**base, **kw})


def source(**kw: Any) -> PostgresSourceConfig:
    base: dict[str, Any] = {
        "id": "ops",
        "dsn_env": "OPS_DSN",
        "tables": [{"name": "s.t", "key": ["id"], "columns": ["a"]}],
    }
    return PostgresSourceConfig.model_validate({**base, **kw})


@pytest.mark.parametrize("name", ["customers", "a.b.c", "sales.cust omers", 'x."y"', "1s.t", ""])
def test_table_name_must_be_schema_dot_table(name: str) -> None:
    with pytest.raises(ValidationError):
        table(name=name)


@pytest.mark.parametrize(
    "field,value",
    [
        ("columns", ["name; DROP TABLE x"]),
        ("columns", ['"name"']),
        ("key", ["id-1"]),
        ("modified_column", "updated at"),
        ("where_equals", {"a b": 1}),
    ],
)
def test_identifiers_are_validated(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        table(**{field: value})


def test_key_and_columns_must_be_non_empty() -> None:
    with pytest.raises(ValidationError):
        table(key=[])
    with pytest.raises(ValidationError):
        table(columns=[])


def test_title_placeholders_must_be_selected_columns() -> None:
    assert table(title="Customer {name} #{id}").title == "Customer {name} #{id}"
    with pytest.raises(ValidationError, match="not a selected column"):
        table(title="{internal_risk_notes}")
    with pytest.raises(ValidationError, match="not a selected column"):
        table(title="{name.__class__}")


def test_acl_defaults_to_deny_and_principals_are_validated() -> None:
    assert table().acl == ()
    with pytest.raises(ValidationError):
        table(acl=["engineering"])


def test_selected_columns_puts_keys_first_without_duplicates() -> None:
    t = table(key=["id"], columns=["name", "id", "tier"])
    assert t.selected_columns == ["id", "name", "tier"]
    assert (t.schema_name, t.table_name) == ("sales", "customers")


def test_source_requires_tables_env_var_name_and_unique_tables() -> None:
    with pytest.raises(ValidationError):
        source(tables=[])
    with pytest.raises(ValidationError):
        source(dsn_env="postgresql://u:p@h/db")  # a DSN pasted where a variable name goes
    t = {"name": "s.t", "key": ["id"], "columns": ["a"]}
    with pytest.raises(ValidationError, match="duplicate"):
        source(tables=[t, t])


def test_shipped_config_loads_both_source_kinds() -> None:
    settings = load_settings(REPO / "config" / "open_context.yaml")
    kinds = {s.id: s.kind for s in settings.sources}
    assert kinds == {"company-docs": "folder", "ops-db": "postgres"}
    ops = settings.source("ops-db")
    assert isinstance(ops, PostgresSourceConfig)
    leads = next(t for t in ops.tables if t.name == "sales.leads")
    assert leads.acl == ()  # deliberately unconfigured: default deny
    customers = next(t for t in ops.tables if t.name == "sales.customers")
    assert "internal_risk_notes" not in customers.selected_columns
    assert "oc-reader-dev" not in str(settings.redacted())  # DSN lives only in the env


def test_unknown_source_kind_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({"sources": [{"id": "x", "kind": "s3", "path": "."}]})


def test_build_connector_requires_the_env_var_and_never_echoes_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPS_DSN", raising=False)
    with pytest.raises(PostgresSourceError, match="OPS_DSN is not set"):
        build_connector(source())
    monkeypatch.setenv("OPS_DSN", "postgresql://u:s3cret@localhost:1/db")
    assert build_connector(source()).source_id == "ops"  # lazy: no connection yet


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        (True, "yes"),
        (False, "no"),
        (Decimal("18500.00"), "18500.00"),
        (date(2026, 1, 2), "2026-01-02"),
        (datetime(2026, 1, 2, 3, 4, tzinfo=UTC), "2026-01-02T03:04:00+00:00"),
        (b"\x00\x01", "[binary data not ingested]"),
        ({"b": 1, "a": [1, 2]}, '{"a": [1, 2], "b": 1}'),
        (42, "42"),
    ],
)
def test_render_value(value: Any, expected: str | None) -> None:
    assert render_value(value) == expected


def test_row_rendering_key_and_title() -> None:
    t = table(key=["id"], columns=["name", "notes"], title="Customer: {name}")
    row = {"id": 7, "name": "Acme {x}", "notes": None}
    key = row_key(t, row)
    assert key == "id=7"
    assert render_title(t, row, key) == "Customer: Acme {x}"  # values are never re-expanded
    assert render_row(t, row) == "Table sales.customers\nid: 7\nname: Acme {x}"  # null omitted
    composite = table(key=["a", "b"], columns=["name"])
    r2 = {"a": 1, "b": "x", "name": "n"}
    assert row_key(composite, r2) == "a=1,b=x"
    assert render_title(composite, r2, "a=1,b=x") == "sales.customers a=1,b=x"

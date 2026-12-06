"""Postgres connector against the seeded sample operations database."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg import errors, sql

from conftest import SamplePg, sample_pg_source
from open_context.core.config import ChunkingConfig, PostgresSourceConfig
from open_context.core.connectors.postgres import (
    ROW_MEDIA_TYPE,
    SCHEMA_MEDIA_TYPE,
    PostgresConnector,
    PostgresSourceError,
)
from open_context.core.embeddings import FakeEmbedder
from open_context.core.ingest.pipeline import IngestPipeline
from open_context.core.models import RawDocument, SourceInfo
from open_context.core.parsers import ParserRegistry
from open_context.core.store.pg_store import PgStore

pytestmark = pytest.mark.integration
EXCLUDED_CANARY = "OC-CANARY-EXCLUDED-COLUMN"
SRC = SourceInfo(id="ops-db", kind="postgres", stale_after_days=365)


def config(**changes: Any) -> PostgresSourceConfig:
    return PostgresSourceConfig.model_validate({**sample_pg_source(), **changes})


def docs(pg: SamplePg, cfg: PostgresSourceConfig | None = None) -> dict[str, RawDocument]:
    connector = PostgresConnector(cfg or config(), pg.reader_dsn)
    return {d.uri: d for d in connector.iter_documents()}


def test_yields_schema_and_row_documents_with_acl_and_citations(
    module_sample_pg: SamplePg,
) -> None:
    got = docs(module_sample_pg)
    base = "postgres://ops-db"
    assert set(got) == {
        f"{base}/catalog.products",
        *(f"{base}/catalog.products/sku={s}" for s in ("ATL-CLOUD", "KES-BATT", "KES-DOCK")),
        *(f"{base}/catalog.products/sku={s}" for s in ("KES-K1", "KES-K2")),
        f"{base}/sales.customers",
        *(f"{base}/sales.customers/id={i}" for i in (1, 2, 3, 4)),
        f"{base}/sales.contract_summary",
        *(f"{base}/sales.contract_summary/contract_id={c}" for c in ("C-2024-007", "C-2026-001")),
        f"{base}/sales.contract_summary/contract_id=C-2026-014",
        f"{base}/sales.leads",
        f"{base}/sales.leads/id=1",
    }
    k2 = got[f"{base}/catalog.products/sku=KES-K2"]
    assert k2.title == "Product: Kestrel K2 (KES-K2)"
    assert k2.media_type == ROW_MEDIA_TYPE
    assert k2.acl == ("group:all-staff", "group:contractors")
    assert k2.sections is not None
    (section,) = k2.sections
    assert section.location.table == "catalog.products"
    assert section.location.row_key == "sku=KES-K2"
    assert "list_price_eur: 18500.00" in section.text
    assert got[f"{base}/sales.contract_summary/contract_id=C-2026-001"].acl == (
        "group:finance",
        "group:executives",
    )
    assert got[f"{base}/sales.leads/id=1"].acl == ()  # no ACL configured: deny
    assert got[f"{base}/sales.leads"].acl == ()  # schema doc shares the table ACL


def test_row_modified_at_comes_from_the_configured_column(module_sample_pg: SamplePg) -> None:
    got = docs(module_sample_pg)
    k1 = got["postgres://ops-db/catalog.products/sku=KES-K1"]
    age = datetime.now(UTC) - k1.modified_at
    assert timedelta(days=799) < age < timedelta(days=801)
    assert k1.modified_at_basis == "source"
    lead = got["postgres://ops-db/sales.leads/id=1"]  # no modified_column
    assert lead.modified_at_basis == "observed"
    schema = got["postgres://ops-db/catalog.products"]
    assert schema.modified_at_basis == "observed"
    assert schema.media_type == SCHEMA_MEDIA_TYPE


def test_schema_document_lists_only_selected_columns(module_sample_pg: SamplePg) -> None:
    schema = docs(module_sample_pg)["postgres://ops-db/sales.customers"]
    assert schema.sections is not None
    text = schema.sections[0].text
    assert "Description: Customer accounts." in text
    assert "- tier (text): Support tier: standard, gold or platinum." in text
    assert "internal_risk_notes" not in text


def test_excluded_column_is_never_read(module_sample_pg: SamplePg) -> None:
    got = docs(module_sample_pg)
    assert not any(EXCLUDED_CANARY in d.model_dump_json() for d in got.values())


def test_reader_without_privilege_on_excluded_column_still_works(sample_pg: SamplePg) -> None:
    """Column-level grants prove the connector never SELECTs unlisted columns."""
    role = sql.Identifier(sample_pg.role)
    with psycopg.connect(sample_pg.admin_url, autocommit=True) as conn:
        conn.execute(sql.SQL("REVOKE SELECT ON sales.customers FROM {}").format(role))
        conn.execute(
            sql.SQL(
                "GRANT SELECT (id, name, industry, region, tier, account_manager, notes, "
                "updated_at) ON sales.customers TO {}"
            ).format(role)
        )
    got = docs(sample_pg)
    assert "postgres://ops-db/sales.customers/id=1" in got
    with (
        psycopg.connect(sample_pg.reader_dsn) as conn,
        pytest.raises(errors.InsufficientPrivilege),
    ):
        conn.execute("SELECT internal_risk_notes FROM sales.customers")


def test_snapshot_transaction_is_read_only_even_for_an_admin(module_sample_pg: SamplePg) -> None:
    connector = PostgresConnector(config(), module_sample_pg.admin_url)
    with connector.snapshot() as conn:
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
        assert conn.execute("SHOW transaction_isolation").fetchone() == ("repeatable read",)
        assert conn.execute("SHOW statement_timeout").fetchone() == ("30s",)
        with pytest.raises(errors.ReadOnlySqlTransaction):
            conn.execute("DELETE FROM sales.leads")
    with psycopg.connect(module_sample_pg.admin_url) as conn:
        assert conn.execute("SELECT count(*) FROM sales.leads").fetchone() == (1,)


def test_reader_role_cannot_write_even_outside_read_only_mode(module_sample_pg: SamplePg) -> None:
    with psycopg.connect(module_sample_pg.reader_dsn, autocommit=True) as conn:
        assert conn.execute("SHOW default_transaction_read_only").fetchone() == ("on",)
        conn.execute("SET default_transaction_read_only = off")
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("DELETE FROM sales.leads")
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("CREATE TABLE sales.x (a int)")


def test_connection_failure_does_not_echo_the_connection_string() -> None:
    connector = PostgresConnector(
        config(), "postgresql://someone:s3cret-pw@127.0.0.1:1/nope?connect_timeout=2"
    )
    with pytest.raises(PostgresSourceError) as exc:
        list(connector.iter_documents())
    assert "s3cret-pw" not in str(exc.value)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__


def test_where_equals_selects_rows(module_sample_pg: SamplePg) -> None:
    cfg = config(
        tables=[
            {
                "name": "catalog.products",
                "key": ["sku"],
                "columns": ["name"],
                "where_equals": {"status": "discontinued"},
                "describe": False,
                "acl": ["group:all-staff"],
            }
        ]
    )
    assert list(docs(module_sample_pg, cfg)) == ["postgres://ops-db/catalog.products/sku=KES-K1"]


def test_row_limit_truncates_with_a_warning(
    module_sample_pg: SamplePg, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = config(
        tables=[
            {
                "name": "catalog.products",
                "key": ["sku"],
                "columns": ["name"],
                "row_limit": 2,
                "describe": False,
                "acl": ["group:all-staff"],
            }
        ]
    )
    with caplog.at_level(logging.WARNING):
        got = docs(module_sample_pg, cfg)
    assert [u.rsplit("=", 1)[1] for u in got] == ["ATL-CLOUD", "KES-BATT"]  # key order
    assert "more than 2 selected rows" in caplog.text


@pytest.mark.parametrize(
    "table",
    [
        {"name": "sales.missing", "key": ["id"], "columns": ["a"]},
        {"name": "sales.customers", "key": ["id"], "columns": ["nope"]},
        {"name": "sales.customers", "key": ["id"], "columns": ["name"], "modified_column": "x"},
        {"name": "sales.customers", "key": ["id"], "columns": ["name"], "where_equals": {"x": 1}},
    ],
)
def test_config_mismatch_fails_before_yielding_that_table(
    module_sample_pg: SamplePg, table: dict[str, Any]
) -> None:
    with pytest.raises(PostgresSourceError):
        list(docs(module_sample_pg, config(tables=[table])))


# -- through the ingest pipeline ---------------------------------------------------------


class Ingest:
    def __init__(self, db_url: str, pg: SamplePg) -> None:
        emb = FakeEmbedder(384)
        self.pg = pg
        self.store = PgStore(db_url, emb.model_id, emb.dim)
        self.store.ensure_schema()
        self.pipe = IngestPipeline(self.store, emb, ParserRegistry.default(), ChunkingConfig())

    def run(self, cfg: PostgresSourceConfig | None = None, now: datetime | None = None) -> None:
        conn = PostgresConnector(cfg or config(), self.pg.reader_dsn)
        if now is not None:
            conn = PostgresConnector(cfg or config(), self.pg.reader_dsn, clock=lambda: now)
        report = self.pipe.run(conn, SRC)
        assert report.errors == []

    def doc(self, uri: str) -> Any:
        return next((d for d in self.store.list_documents(SRC.id) if d.uri == uri), None)

    def admin(self, statement: str) -> None:
        with psycopg.connect(self.pg.admin_url, autocommit=True) as c:
            c.execute(statement)  # type: ignore[arg-type]


def test_observed_time_is_kept_until_content_changes(db_url: str, sample_pg: SamplePg) -> None:
    ing = Ingest(db_url, sample_pg)
    schema_uri = "postgres://ops-db/sales.customers"
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    ing.run(now=t0)
    assert ing.doc(schema_uri).source_modified_at == t0
    assert ing.doc(schema_uri).metadata["modified_at_basis"] == "observed"
    ing.run(now=t0 + timedelta(days=30))  # unchanged: still "last changed at t0"
    assert ing.doc(schema_uri).source_modified_at == t0
    ing.admin("COMMENT ON TABLE sales.customers IS 'Customer accounts (CRM export).'")
    ing.run(now=t0 + timedelta(days=60))
    assert ing.doc(schema_uri).source_modified_at == t0 + timedelta(days=60)


def test_row_changes_and_deletes_are_reflected_on_reingest(
    db_url: str, sample_pg: SamplePg
) -> None:
    ing = Ingest(db_url, sample_pg)
    ing.run()
    k1 = "postgres://ops-db/catalog.products/sku=KES-K1"
    assert ing.doc(k1).metadata["modified_at_basis"] == "source"
    ing.admin(
        "UPDATE catalog.products SET status = 'archived', updated_at = now() WHERE sku = 'KES-K1'"
    )
    ing.admin("DELETE FROM catalog.products WHERE sku = 'KES-BATT'")
    ing.run()
    assert datetime.now(UTC) - ing.doc(k1).source_modified_at < timedelta(minutes=5)
    chunks = ing.store.list_chunks(ing.doc(k1).id)
    assert "status: archived" in chunks[0].text
    assert ing.doc("postgres://ops-db/catalog.products/sku=KES-BATT") is None


def test_failed_snapshot_keeps_previous_data(db_url: str, sample_pg: SamplePg) -> None:
    """A table that disappears aborts the run: nothing is removed, source not re-marked."""
    ing = Ingest(db_url, sample_pg)
    ing.run()
    before = {d.uri for d in ing.store.list_documents(SRC.id)}
    ing.admin("ALTER TABLE catalog.products RENAME TO products_old")
    with pytest.raises(PostgresSourceError, match=r"catalog\.products not found"):
        ing.pipe.run(PostgresConnector(config(), sample_pg.reader_dsn), SRC)
    assert {d.uri for d in ing.store.list_documents(SRC.id)} == before

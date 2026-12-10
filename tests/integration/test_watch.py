"""``oc watch``: new, changed and deleted files and rows are re-ingested on their own,
with the usual ACLs, and the knowledge graph follows."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

from conftest import (
    REPO,
    SamplePg,
    copy_text_docs,
    sample_pg_source,
    two_source_settings,
)
from open_context.core.config import Settings
from open_context.core.ingest.activity import record_activity
from open_context.core.ingest.fingerprint import folder_fingerprint
from open_context.core.ingest.pipeline import IngestPipeline
from open_context.core.ingest.runner import INGEST_LOCK_ID, IngestRunner, read_state
from open_context.core.ingest.watch import SourceWatcher, log_poll
from open_context.core.service import ContextService, NotFoundError

pytestmark = pytest.mark.integration
ENV = "OC_TEST_SAMPLE_PG_URL"
ONTOLOGY = REPO / "config" / "ontology.yaml"
SECRET = "OC-CANARY-WATCH-NEW-FILE"
NEW_FILE = "engineering/robot_firmware_notes.md"
NEW_TEXT = f"# Firmware notes\n\nThe Kestrel K2 firmware 4.2 fixes the dock handshake. {SECRET}\n"


@pytest.fixture
def setup(
    db_url: str, sample_pg: SamplePg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Settings, Path, SamplePg]]:
    monkeypatch.setenv(ENV, sample_pg.reader_dsn)
    docs = copy_text_docs(tmp_path / "docs")
    onto = tmp_path / "ontology.yaml"
    onto.write_bytes(ONTOLOGY.read_bytes())
    settings = two_source_settings(db_url, docs, sample_pg_source(ENV))
    settings.graph.ontology = onto
    yield settings, docs, sample_pg


def _ids(results: list) -> list[str]:  # type: ignore[type-arg]
    return sorted(r.source_id for r in results)


@contextmanager
def _service(settings: Settings) -> Iterator[ContextService]:
    svc = ContextService.from_settings(settings)
    try:
        yield svc
    finally:
        svc.close()


def _titles(settings: Settings, user: str, query: str = "firmware dock handshake") -> list[str]:
    with _service(settings) as svc:
        return [h.citation.document_title for h in svc.search(user, query, k=8).hits]


def _mentions(svc: ContextService, user: str, entity_id: str) -> list[str]:
    return [m.citation.document_title for m in svc.get_entity(user, entity_id).mentions]


def test_changes_are_ingested_after_they_settle(
    setup: tuple[Settings, Path, SamplePg],
) -> None:
    settings, docs, pg = setup
    w = SourceWatcher(lambda: settings)

    # Fresh store: the first poll only notes the difference, the second ingests.
    first = w.poll()
    assert first.ingested == [] and sorted(first.waiting) == ["company-docs", "ops-db"]
    second = w.poll()
    assert _ids(second.ingested) == ["company-docs", "ops-db"]
    assert all(r.ok for r in second.ingested)
    assert second.graph is not None and second.graph.issues == []
    entities = second.graph.entities
    assert w.poll().ingested == [] and w.poll().graph is None  # nothing changed

    # A new file in a folder whose _acl.yaml says engineering only.
    (docs / NEW_FILE).write_text(NEW_TEXT, "utf-8")
    assert w.poll().waiting == ["company-docs"]
    res = w.poll()
    assert _ids(res.ingested) == ["company-docs"] and res.graph is not None
    assert "Firmware notes" in _titles(settings, "alice")
    assert "Firmware notes" not in _titles(settings, "dave")
    with _service(settings) as svc:
        assert "Firmware notes" in _mentions(svc, "alice", "Product:KES-K2")
        assert "Firmware notes" not in _mentions(svc, "dave", "Product:KES-K2")

    # A new customer row in the source database becomes an entity for staff only.
    with psycopg.connect(pg.admin_url) as conn:
        conn.execute(
            "INSERT INTO sales.customers (id, name, industry, region, tier, account_manager, "
            "notes, updated_at) VALUES (9, 'Lumen Pharma', 'pharma', 'Belgium', 'gold', "
            "'Priya Nair', 'New pilot.', now())"
        )
    w.poll()
    res = w.poll()
    assert _ids(res.ingested) == ["ops-db"]
    assert res.graph is not None and res.graph.entities == entities + 1
    with _service(settings) as svc:
        assert svc.get_entity("bob", "Customer:9").label == "Lumen Pharma"
        with pytest.raises(NotFoundError):
            svc.get_entity("dave", "Customer:9")

    # Deleting the file removes it from the index.
    (docs / NEW_FILE).unlink()
    w.poll()
    assert _ids(w.poll().ingested) == ["company-docs"]
    assert "Firmware notes" not in _titles(settings, "alice")


def test_acl_change_is_picked_up(setup: tuple[Settings, Path, SamplePg]) -> None:
    settings, docs, _ = setup
    (docs / NEW_FILE).write_text(NEW_TEXT, "utf-8")
    w = SourceWatcher(lambda: settings, settle=False)
    w.poll()
    assert "Firmware notes" in _titles(settings, "alice")
    acl = docs / "engineering" / "_acl.yaml"
    acl.write_text(
        acl.read_text("utf-8") + "  robot_firmware_notes.md: [group:executives]\n", "utf-8"
    )
    assert _ids(w.poll().ingested) == ["company-docs"]
    assert "Firmware notes" not in _titles(settings, "alice")
    assert "Firmware notes" in _titles(settings, "carol")


def test_a_broken_source_is_not_retried_until_it_changes(
    setup: tuple[Settings, Path, SamplePg],
) -> None:
    settings, docs, _ = setup
    w = SourceWatcher(lambda: settings, settle=False)
    assert all(r.ok for r in w.poll().ingested)
    acl = docs / "engineering" / "_acl.yaml"
    good = acl.read_text("utf-8")
    acl.write_text("default: [not a principal\n", "utf-8")
    res = w.poll()
    (failed,) = res.ingested
    assert failed.report is None and "AclManifestError" in (failed.aborted or "")
    # Aborted runs change nothing, so the previous documents and ACLs stay.
    assert "Deployment Runbook: Halcyon Atlas" in _titles(
        settings, "alice", "deployment runbook rollback"
    )
    assert w.poll().ingested == []  # same broken state: not retried
    acl.write_text(good, "utf-8")
    assert [r.ok for r in w.poll().ingested] == [True]


def test_ontology_change_rebuilds_only_the_graph(
    setup: tuple[Settings, Path, SamplePg],
) -> None:
    settings, _, _ = setup
    w = SourceWatcher(lambda: settings, settle=False)
    w.poll()
    onto = settings.graph.ontology
    assert onto is not None
    onto.write_text(onto.read_text("utf-8") + "\n# edited\n", "utf-8")
    res = w.poll()
    assert res.ingested == [] and res.graph is not None
    # A broken ontology is reported once, then left alone until it changes.
    onto.write_text("types: [", "utf-8")
    res = w.poll()
    assert res.graph is None and res.graph_error and "OntologyError" in res.graph_error
    assert w.poll().graph_error is None


def test_manual_ingest_records_state_so_the_watcher_skips_it(
    setup: tuple[Settings, Path, SamplePg],
) -> None:
    settings, _, _ = setup
    runner = IngestRunner(settings)
    with runner.lock():
        assert all(r.ok for r in runner.ingest(settings.sources))
        runner.build_graph()
    assert set(read_state(settings.database.url)) == {
        "source:company-docs",
        "source:ops-db",
        "graph",
    }
    res = SourceWatcher(lambda: settings, settle=False).poll()
    assert res.ingested == [] and res.graph is None


def test_ingest_lock_is_exclusive(setup: tuple[Settings, Path, SamplePg]) -> None:
    settings, _, _ = setup
    runner = IngestRunner(settings)
    with runner.lock(), psycopg.connect(settings.database.url, autocommit=True) as other:
        row = other.execute("SELECT pg_try_advisory_lock(%s)", (INGEST_LOCK_ID,)).fetchone()
        assert row == (False,)
    with psycopg.connect(settings.database.url, autocommit=True) as other:
        row = other.execute("SELECT pg_try_advisory_lock(%s)", (INGEST_LOCK_ID,)).fetchone()
        assert row == (True,)


def test_logs_name_sources_and_counts_only(
    setup: tuple[Settings, Path, SamplePg], caplog: pytest.LogCaptureFixture
) -> None:
    settings, docs, _ = setup
    (docs / NEW_FILE).write_text(NEW_TEXT, "utf-8")
    caplog.set_level(logging.DEBUG)
    w = SourceWatcher(lambda: settings, settle=False)
    log_poll(w.poll())
    text = caplog.text
    assert "company-docs: re-ingested" in text and "graph rebuilt" in text
    for secret in (SECRET, "OC-CANARY-CONTRACT-NORTHWIND", "OC-CANARY-EXCLUDED-COLUMN", "612000"):
        assert secret not in text


def test_ingest_activity_is_reported(
    setup: tuple[Settings, Path, SamplePg], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The debug banner's status (D59): phases and times only, never file names."""
    settings, _, _ = setup
    with _service(settings) as svc:
        assert svc.ingest_activity().enabled is False  # off by default
    settings.debug.ingest_status = True
    with _service(settings) as svc:
        w = SourceWatcher(lambda: settings)
        w.poll()  # the store is created by the first ingest, so nothing to record yet
        assert svc.ingest_activity().phase == "unknown"

        during: list[tuple[str, str | None]] = []
        original = IngestPipeline.run

        def spy(self, connector, source):  # type: ignore[no-untyped-def]
            a = svc.ingest_activity()
            during.append((a.phase, a.source_id))
            return original(self, connector, source)

        monkeypatch.setattr(IngestPipeline, "run", spy)
        w.poll()
        assert sorted(during) == [("ingesting", "company-docs"), ("ingesting", "ops-db")]
        done = svc.ingest_activity()
        assert done.phase == "idle" and done.source_id is None
        assert ".md" not in done.model_dump_json()

        url = settings.database.url
        record_activity(url, "ingesting", "company-docs")  # nobody holds the lock
        assert svc.ingest_activity().phase == "interrupted"
        record_activity(url, "idle", heartbeat_s=1)
        with psycopg.connect(url, autocommit=True) as c:
            c.execute("UPDATE ingest_activity SET updated_at = now() - interval '10 seconds'")
        assert svc.ingest_activity().phase == "stopped"


class _FakeLLM:
    model_id = "fake:proposer"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, system: str, user: str) -> str:
        self.calls += 1
        return (
            '{"types": [{"name": "Supplier", "description": "A parts supplier."}], '
            '"relations": [{"name": "supplies", "domain": "Supplier", "range": "Product"}]}'
        )


def test_proposals_are_applied_automatically(
    setup: tuple[Settings, Path, SamplePg], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With auto_apply the watcher adds proposed types to the ontology (D60)."""
    settings, _, _ = setup
    assert settings.graph.ontology is not None
    onto = settings.graph.ontology
    before = onto.read_text(encoding="utf-8")
    settings.graph.proposal.enabled = True
    settings.graph.proposal.auto_apply = True
    settings.graph.proposal.out = tmp_path / "ontology.proposed.yaml"
    settings.graph.proposal.backup_dir = tmp_path / "backups"
    llm = _FakeLLM()
    monkeypatch.setattr("open_context.core.ingest.watch.build_proposal_llm", lambda _s: llm)

    w = SourceWatcher(lambda: settings)
    w.poll()
    applied = w.poll()  # ingests, builds the graph, proposes, applies
    assert llm.calls == 1 and applied.apply_error is None and applied.applied is not None
    assert applied.applied.types_added == ["Supplier"]
    text = onto.read_text(encoding="utf-8")
    assert "Supplier:" in text and "supplies:" in text
    assert text.startswith(before.split("\n", 1)[0])  # the header comment is kept
    assert applied.applied.backup.read_text(encoding="utf-8") == before

    rebuilt = w.poll()  # the changed ontology rebuilds the graph; nothing new to propose
    assert rebuilt.graph is not None and rebuilt.ingested == [] and llm.calls == 1
    with _service(settings) as svc:
        schema = svc.graph_schema("carol")
        # a proposed type has no mapping, so it builds no entities and is not shown
        assert "Supplier" not in {t.name for t in schema.types}


def test_service_reloads_a_changed_ontology(setup: tuple[Settings, Path, SamplePg]) -> None:
    """The API picks up an ontology the watcher changed, without a restart (D60)."""
    settings, _, _ = setup
    assert settings.graph.ontology is not None
    w = SourceWatcher(lambda: settings)
    w.poll()
    w.poll()
    with _service(settings) as svc:
        old = {t.name: t.description for t in svc.graph_schema("carol").types}
        assert "Product" in old
        path = settings.graph.ontology
        text = path.read_text(encoding="utf-8")
        assert old["Product"] in text
        path.write_text(text.replace(old["Product"], "Reloaded description."), encoding="utf-8")
        os.utime(path, ns=(time.time_ns(), time.time_ns() + 1_000_000_000))
        new = {t.name: t.description for t in svc.graph_schema("carol").types}
        assert new["Product"] == "Reloaded description."
        path.write_text("types: [broken", encoding="utf-8")
        os.utime(path, ns=(time.time_ns(), time.time_ns() + 2_000_000_000))
        kept = {t.name: t.description for t in svc.graph_schema("carol").types}
        assert kept["Product"] == "Reloaded description."  # a broken file keeps the last one


def test_folder_fingerprint(tmp_path: Path) -> None:
    root = tmp_path / "d"
    (root / "a").mkdir(parents=True)
    (root / "a" / "x.md").write_text("one", "utf-8")
    fp = folder_fingerprint(root)
    assert folder_fingerprint(root) == fp
    (root / "a" / "_acl.yaml").write_text("default: [group:x]\n", "utf-8")
    fp2 = folder_fingerprint(root)
    assert fp2 != fp
    (root / "a" / "x.md").write_text("two, longer", "utf-8")
    assert folder_fingerprint(root) != fp2

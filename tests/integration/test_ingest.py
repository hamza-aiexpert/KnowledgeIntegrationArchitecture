"""Ingest slice: connector -> parse -> chunk -> embed -> store (real Postgres)."""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest

from open_context.core.config import ChunkingConfig
from open_context.core.connectors.folder import FolderConnector
from open_context.core.embeddings import FakeEmbedder
from open_context.core.ingest.pipeline import IngestPipeline
from open_context.core.models import SourceInfo
from open_context.core.parsers import ParserRegistry
from open_context.core.store.pg_store import PgStore, SchemaMismatchError

pytestmark = pytest.mark.integration
SRC = SourceInfo(id="company-docs", kind="folder", stale_after_days=365)


def _setup(db_url: str) -> tuple[PgStore, IngestPipeline]:
    emb = FakeEmbedder(384)
    store = PgStore(db_url, emb.model_id, emb.dim)
    store.ensure_schema()
    return store, IngestPipeline(store, emb, ParserRegistry.default(), ChunkingConfig())


def _chunk_rows(db_url: str) -> list[tuple[object, ...]]:
    with psycopg.connect(db_url) as c:
        return c.execute(
            "SELECT id, source_id, source_uri, content_hash, ingested_at, source_modified_at, "
            "acl, location, text FROM chunks ORDER BY id"
        ).fetchall()


def test_ingest_records_full_provenance(db_url: str, text_docs: Path) -> None:
    store, pipe = _setup(db_url)
    report = pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    assert report.errors == []
    assert report.documents_written == report.documents_seen == 14
    rows = _chunk_rows(db_url)
    assert len(rows) == report.chunks_written >= 14
    for _cid, sid, uri, chash, ing, mod, acl, loc, text in rows:
        assert sid == "company-docs" and str(uri).startswith("file://company-docs/")
        assert len(str(chash)) == 64 and ing is not None and mod is not None
        assert isinstance(acl, list) and loc is not None and text
    # default deny is stored as an explicit empty ACL, never NULL
    docs = {d.uri: d for d in store.list_documents(SRC.id)}
    assert docs["file://company-docs/legacy/unassigned_notes.md"].acl == ()


def test_reingest_is_idempotent(db_url: str, text_docs: Path) -> None:
    _, pipe = _setup(db_url)
    pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    first = [r[0] for r in _chunk_rows(db_url)]
    pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    assert [r[0] for r in _chunk_rows(db_url)] == first


def test_unchanged_documents_are_skipped(
    db_url: str, text_docs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-run parses and embeds only new or changed files."""
    _, pipe = _setup(db_url)
    pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    built: list[str] = []
    original = pipe.build_document

    def spy(source_id, raw, now, previous=None):  # type: ignore[no-untyped-def]
        built.append(raw.uri)
        return original(source_id, raw, now, previous)

    monkeypatch.setattr(pipe, "build_document", spy)
    again = pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    assert built == [] and again.documents_written == 0
    assert again.documents_unchanged == again.documents_seen == 14
    assert again.documents_removed == 0

    (text_docs / "public" / "new_note.md").write_text("# New note\n\nHello.\n", encoding="utf-8")
    added = pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    assert built == ["file://company-docs/public/new_note.md"]
    assert (added.documents_written, added.documents_unchanged) == (1, 14)


def test_acl_or_chunking_change_rewrites_affected_documents(db_url: str, text_docs: Path) -> None:
    store, pipe = _setup(db_url)
    pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    (text_docs / "hr" / "_acl.yaml").write_text("default: [group:hr]\n", encoding="utf-8")
    report = pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    assert report.documents_written == 1  # salary bands lost its executives entry
    docs = {d.uri: d for d in store.list_documents(SRC.id)}
    assert docs["file://company-docs/hr/salary_bands_2026.md"].acl == ("group:hr",)
    other = IngestPipeline(
        store, FakeEmbedder(384), ParserRegistry.default(), ChunkingConfig(max_chars=800)
    )
    report = other.run(FolderConnector(SRC.id, text_docs), SRC)
    assert report.documents_written == report.documents_seen and report.documents_unchanged == 0


def test_acl_change_is_applied_on_reingest(db_url: str, text_docs: Path) -> None:
    _, pipe = _setup(db_url)
    pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    (text_docs / "engineering" / "_acl.yaml").write_text(
        "default: [group:engineering]\n", encoding="utf-8"
    )  # postmortem no longer shared with executives
    pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    uri = "file://company-docs/engineering/incident_postmortem_2026_09.md"
    with psycopg.connect(db_url) as c:
        acls = c.execute("SELECT DISTINCT acl FROM chunks WHERE source_uri = %s", (uri,)).fetchall()
    assert acls == [(["group:engineering"],)]


def test_deleted_file_is_removed(db_url: str, text_docs: Path) -> None:
    _, pipe = _setup(db_url)
    pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    (text_docs / "hr" / "salary_bands_2026.md").unlink()
    report = pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    assert report.documents_removed == 1
    with psycopg.connect(db_url) as c:
        n = c.execute(
            "SELECT count(*) FROM chunks WHERE text LIKE %s", ("%OC-CANARY-SALARY-BANDS%",)
        ).fetchone()
    assert n == (0,)


def test_failed_reingest_fails_closed(
    db_url: str, text_docs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a document can't be re-ingested, its old version (and old ACL) is removed."""
    store, pipe = _setup(db_url)
    pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    original = pipe.build_document

    def flaky(source_id, raw, now, previous=None):  # type: ignore[no-untyped-def]
        if raw.uri.endswith("budget_2027_draft.md"):
            raise RuntimeError("parser crashed")
        return original(source_id, raw, now, previous)

    monkeypatch.setattr(pipe, "build_document", flaky)
    budget = text_docs / "finance" / "budget_2027_draft.md"
    budget.write_text(budget.read_text(encoding="utf-8") + "\nRevised.\n", encoding="utf-8")
    report = pipe.run(FolderConnector(SRC.id, text_docs), SRC)
    assert len(report.errors) == 1
    uris = {d.uri for d in store.list_documents(SRC.id)}
    assert "file://company-docs/finance/budget_2027_draft.md" not in uris
    with psycopg.connect(db_url) as c:
        last = c.execute("SELECT last_ingested_at FROM sources").fetchone()
    assert last is not None  # first (clean) run marked it; the failed run did not update it


def test_embedding_model_mismatch_is_refused(db_url: str) -> None:
    PgStore(db_url, "model-a", 384).ensure_schema()
    PgStore(db_url, "model-a", 384).ensure_schema()  # idempotent
    with pytest.raises(SchemaMismatchError):
        PgStore(db_url, "model-b", 384).ensure_schema()

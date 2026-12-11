"""Run ingestion and the graph build, shared by ``oc ingest`` and ``oc watch``.

One run at a time: a session-level advisory lock is held for the whole run, so a
manual ``oc ingest`` and the watcher never write the same source together.

After a source is ingested without errors, its fingerprint (taken *before* the
run) is stored in ``ingest_state``; the watcher compares against it. A change
made during the run therefore shows up as a new difference and is picked up next.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import psycopg

from open_context.core.config import Settings, SourceConfig
from open_context.core.connectors import build_connector, source_info
from open_context.core.connectors.folder import AclManifestError
from open_context.core.connectors.postgres import PostgresSourceError
from open_context.core.embeddings import build_embedder
from open_context.core.ingest.activity import INGEST_LOCK_ID, record_activity
from open_context.core.ingest.fingerprint import ontology_fingerprint, source_fingerprint
from open_context.core.ingest.pipeline import IngestPipeline
from open_context.core.models import GraphBuildReport, IngestReport

if TYPE_CHECKING:
    from open_context.core.graph.extract import ExtractionReport
from open_context.core.parsers import ParserRegistry
from open_context.core.store.pg_store import PgStore

log = logging.getLogger(__name__)

GRAPH_KEY = "graph"


def source_key(source_id: str) -> str:
    """``ingest_state`` key of a source."""
    return f"source:{source_id}"


def read_state(url: str) -> dict[str, str]:
    """All stored fingerprints (empty if the table does not exist yet)."""
    with psycopg.connect(url) as conn:
        exists = conn.execute("SELECT to_regclass('ingest_state') IS NOT NULL").fetchone()
        if not exists or not exists[0]:
            return {}
        rows = conn.execute("SELECT key, fingerprint FROM ingest_state").fetchall()
    return {k: v for k, v in rows}


def write_state(url: str, key: str, fingerprint: str) -> None:
    """Store the fingerprint of what was just ingested or built.

    Skipped if the store predates ``ingest_state`` (e.g. ``oc graph build`` alone on
    an old store); the watcher then just repeats that work once.
    """
    with psycopg.connect(url) as conn:
        exists = conn.execute("SELECT to_regclass('ingest_state') IS NOT NULL").fetchone()
        if not exists or not exists[0]:
            log.info("ingest_state does not exist yet; run `oc init-db`")
            return
        conn.execute(
            "INSERT INTO ingest_state (key, fingerprint) VALUES (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET fingerprint = EXCLUDED.fingerprint, "
            "updated_at = now()",
            (key, fingerprint),
        )


@dataclass
class SourceResult:
    """Outcome of ingesting one source."""

    source_id: str
    report: IngestReport | None
    """None if the run aborted before changing anything."""
    aborted: str | None = None
    """Why it aborted (exception type and a message without credentials)."""

    @property
    def ok(self) -> bool:
        """Ingested with no per-document errors."""
        return self.report is not None and not self.report.errors


class IngestRunner:
    """Ingests sources and rebuilds the graph for one ``Settings``."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pipeline: IngestPipeline | None = None

    @property
    def url(self) -> str:
        """The store's database URL."""
        return self._settings.database.url

    def _ready(self) -> IngestPipeline:
        if self._pipeline is None:  # loading the embedding model is slow: do it once
            embedder = build_embedder(self._settings.embedding)
            store = PgStore(self.url, embedder.model_id, self._settings.embedding.dim)
            store.ensure_schema()
            self._pipeline = IngestPipeline(
                store, embedder, ParserRegistry.default(), self._settings.chunking
            )
        return self._pipeline

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Hold the ingest lock (waits for another run to finish)."""
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute("SELECT pg_advisory_lock(%s)", (INGEST_LOCK_ID,))
            try:
                yield
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (INGEST_LOCK_ID,))

    def ingest(self, sources: Sequence[SourceConfig]) -> list[SourceResult]:
        """Ingest each source; record its fingerprint when it went through cleanly.

        Call inside ``lock()``.
        """
        pipeline = self._ready()
        results: list[SourceResult] = []
        for cfg in sources:
            record_activity(self.url, "ingesting", cfg.id)
            try:
                fingerprint: str | None = source_fingerprint(self._settings, cfg)
            except Exception as e:  # only means "cannot skip it next time"
                log.warning("%s: no fingerprint (%s)", cfg.id, type(e).__name__)
                fingerprint = None
            try:
                report = pipeline.run(build_connector(cfg), source_info(self._settings, cfg))
            except (PostgresSourceError, AclManifestError, psycopg.Error) as e:
                # The run aborted before removing anything; previous data stays as it was.
                results.append(SourceResult(cfg.id, None, f"{type(e).__name__}: {e}"))
                continue
            result = SourceResult(cfg.id, report)
            if result.ok and fingerprint is not None:
                write_state(self.url, source_key(cfg.id), fingerprint)
            results.append(result)
        return results

    def finished(self, heartbeat_s: int | None = None) -> None:
        """Record that no run is in progress (for the debug banner, D59)."""
        record_activity(self.url, "idle", heartbeat_s=heartbeat_s)

    def extract(self, limit: int | None = None) -> ExtractionReport:
        """Find entities in a few due documents with the local LLM (D61).

        Raises ``OntologyError`` if the ontology cannot be loaded and
        ``OntologyProposalError`` if no local LLM is configured. Call inside ``lock()``.
        """
        from open_context.core.graph.extract import run_extraction
        from open_context.core.ontology import load_ontology
        from open_context.core.ontology_propose import (
            OntologyProposalError,
            build_proposal_llm,
        )

        path = self._settings.graph.ontology
        if path is None:
            raise ValueError("no ontology configured (graph.ontology)")
        self._ready()  # the store schema (graph_extractions) must exist
        ontology = load_ontology(path, self._settings)
        cfg = self._settings.graph.extraction
        if cfg.engine == "trustgraph":
            from open_context.core.graph.trustgraph import (
                TrustGraphClient,
                run_trustgraph_extraction,
            )

            client = TrustGraphClient(
                cfg.trustgraph, allow_remote=self._settings.llm.allow_remote_documents
            )
            record_activity(self.url, "extracting")
            try:
                return run_trustgraph_extraction(self.url, ontology, cfg, client, limit=limit)
            finally:
                client.close()
        llm = build_proposal_llm(self._settings)
        if llm is None:
            raise OntologyProposalError("llm.provider is off")
        record_activity(self.url, "extracting")
        try:
            return run_extraction(
                self.url, ontology, self._settings.graph.extraction, llm, limit=limit
            )
        finally:
            close = getattr(llm, "close", None)
            if close is not None:
                close()

    def build_graph(self) -> GraphBuildReport:
        """Rebuild the graph and record the ontology's fingerprint.

        Raises ``OntologyError`` if the ontology cannot be loaded. Call inside ``lock()``.
        """
        from open_context.core.graph.builder import GraphBuilder
        from open_context.core.ontology import load_ontology

        path = self._settings.graph.ontology
        if path is None:
            raise ValueError("no ontology configured (graph.ontology)")
        record_activity(self.url, "graph")
        fingerprint = ontology_fingerprint(path)
        ontology = load_ontology(path, self._settings)
        extract_types: frozenset[str] | None = None
        if self._settings.graph.extraction.enabled:
            from open_context.core.graph.extract import extractable_types

            extract_types = frozenset(extractable_types(ontology, self._settings.graph.extraction))
        report = GraphBuilder(self.url, ontology, extract_types=extract_types).build()
        write_state(self.url, GRAPH_KEY, fingerprint)
        return report

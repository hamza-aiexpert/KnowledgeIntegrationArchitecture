"""Re-ingest sources automatically when they change (``oc watch``).

Every poll the watcher reloads the config, fingerprints each source and the
ontology (see ``fingerprint.py``) and compares them with what was last ingested
(``ingest_state``):

* A source is re-ingested when its fingerprint differs from the stored one and
  was the same on the previous poll. Waiting one poll means a file that is still
  being copied is not ingested half-written. With ``settle=False`` (``--once``) a
  difference is ingested at once.
* The graph is rebuilt after any source was ingested, and when the ontology file
  changed.
* A source whose ingest failed is not retried until its fingerprint changes
  again, so a broken file does not cause a re-ingest on every poll.

Ingestion is the same code path as ``oc ingest`` (same ACL handling, fail-closed
removal, advisory lock). Logs name only sources and counts, never content.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from open_context.core.config import Settings
from open_context.core.graph.extract import ExtractionReport
from open_context.core.ingest.activity import record_activity
from open_context.core.ingest.fingerprint import ontology_fingerprint, source_fingerprint
from open_context.core.ingest.runner import (
    GRAPH_KEY,
    IngestRunner,
    SourceResult,
    read_state,
    source_key,
)
from open_context.core.models import GraphBuildReport
from open_context.core.ontology_propose import (
    AppliedProposal,
    OntologyProposalError,
    ProposalResult,
    apply_proposal,
    build_proposal_llm,
    propose_from_settings,
)

log = logging.getLogger(__name__)


@dataclass
class PollResult:
    """What one poll did."""

    ingested: list[SourceResult] = field(default_factory=list)
    graph: GraphBuildReport | None = None
    graph_error: str | None = None
    waiting: list[str] = field(default_factory=list)
    """Sources with a change that is waiting one more poll to settle."""
    proposal: ProposalResult | None = None
    proposal_error: str | None = None
    extraction: ExtractionReport | None = None
    """Entities found in documents this poll (``graph.extraction``, D61)."""
    extraction_error: str | None = None
    applied: AppliedProposal | None = None
    """Additions written to the ontology (``graph.proposal.auto_apply``, D60)."""
    apply_error: str | None = None


class SourceWatcher:
    """Polls sources and re-ingests the ones that changed."""

    def __init__(
        self,
        load_settings: Callable[[], Settings],
        *,
        settle: bool = True,
        runner_factory: Callable[[Settings], IngestRunner] = IngestRunner,
    ) -> None:
        self._load = load_settings
        self._settle = settle
        self._factory = runner_factory
        self._settings: Settings | None = None
        self._runner: IngestRunner | None = None
        self._seen: dict[str, str] = {}
        """Fingerprint seen on the previous poll, per key, while it differs from the store."""
        self._failed: dict[str, str] = {}
        """Fingerprint whose ingest or build failed, per key: skipped until it changes."""
        self._heartbeat: int | None = None
        """Poll interval while ``run`` is looping; lets the UI tell a stopped watcher (D59)."""

    def _current(self) -> tuple[Settings, IngestRunner]:
        try:
            settings = self._load()
        except Exception as e:
            if self._settings is None or self._runner is None:
                raise
            log.error("config cannot be loaded (%s); keeping the previous one", type(e).__name__)
            return self._settings, self._runner
        if settings != self._settings or self._runner is None:
            if self._settings is not None:
                log.info("config changed; reloading")
            self._settings, self._runner = settings, self._factory(settings)
        return settings, self._runner

    def _due(self, key: str, fingerprint: str, stored: dict[str, str]) -> bool:
        if stored.get(key) == fingerprint or self._failed.get(key) == fingerprint:
            self._seen.pop(key, None)
            return False
        if not self._settle or self._seen.get(key) == fingerprint:
            return True
        self._seen[key] = fingerprint
        return False

    def poll(self) -> PollResult:
        """Check every source once and ingest what changed."""
        settings, runner = self._current()
        result = PollResult()
        stored = read_state(runner.url)
        due = []
        fingerprints: dict[str, str] = {}
        for cfg in settings.sources:
            key = source_key(cfg.id)
            try:
                fp = source_fingerprint(settings, cfg)
            except Exception as e:
                log.warning("%s: cannot check for changes (%s)", cfg.id, type(e).__name__)
                continue
            fingerprints[key] = fp
            if self._due(key, fp, stored):
                due.append(cfg)
            elif key in self._seen:
                result.waiting.append(cfg.id)

        onto = settings.graph.ontology
        onto_fp: str | None = None
        if onto is not None:
            try:
                onto_fp = ontology_fingerprint(onto)
            except OSError as e:
                log.warning("ontology cannot be read (%s)", type(e).__name__)

        with runner.lock():
            if due:
                result.ingested = runner.ingest(due)
                for r in result.ingested:
                    key = source_key(r.source_id)
                    self._seen.pop(key, None)
                    if r.ok:
                        self._failed.pop(key, None)
                    else:
                        self._failed[key] = fingerprints[key]
            if settings.graph.extraction.enabled and onto is not None:
                # A few documents per poll; the rest follow on later polls.
                try:
                    result.extraction = runner.extract()
                except Exception as e:
                    result.extraction_error = f"{type(e).__name__}: {e}"
            graph_due = onto is not None and (
                any(r.report is not None for r in result.ingested)
                or (result.extraction is not None and result.extraction.documents > 0)
                or (
                    onto_fp is not None
                    and onto_fp != stored.get(GRAPH_KEY)
                    and onto_fp != self._failed.get(GRAPH_KEY)
                )
            )
            if graph_due:
                try:
                    result.graph = runner.build_graph()
                    self._failed.pop(GRAPH_KEY, None)
                except Exception as e:
                    result.graph_error = f"{type(e).__name__}: {e}"
                    if onto_fp is not None:
                        self._failed[GRAPH_KEY] = onto_fp
            if settings.graph.proposal.enabled and any(r.ok for r in result.ingested):
                record_activity(runner.url, "proposal")
                try:
                    llm = build_proposal_llm(settings)
                    if llm is None:
                        raise OntologyProposalError("llm.provider is off")
                    try:
                        result.proposal = propose_from_settings(settings, llm, force=True)
                    finally:
                        close = getattr(llm, "close", None)
                        if close is not None:
                            close()
                except Exception as e:
                    result.proposal_error = f"{type(e).__name__}: {e}"
                if (
                    settings.graph.proposal.auto_apply
                    and result.proposal is not None
                    and result.proposal.changed
                ):
                    # The changed ontology is picked up by the next poll, which
                    # rebuilds the graph (its fingerprint no longer matches).
                    try:
                        result.applied = apply_proposal(settings, result.proposal)
                    except Exception as e:
                        result.apply_error = f"{type(e).__name__}: {e}"
            if result.waiting:
                record_activity(
                    runner.url, "waiting", result.waiting[0], heartbeat_s=self._heartbeat
                )
            else:
                runner.finished(self._heartbeat)
        return result

    def run(self, interval: float, stop: threading.Event | None = None) -> None:
        """Poll every ``interval`` seconds until ``stop`` is set (or forever)."""
        stop = stop or threading.Event()
        self._heartbeat = max(1, round(interval))
        while not stop.is_set():
            try:
                log_poll(self.poll())
            except Exception as e:  # e.g. the database is down: try again next time
                log.error("poll failed (%s)", type(e).__name__)
            stop.wait(interval)


def log_poll(result: PollResult) -> None:
    """Log what a poll did: source ids and counts only."""
    for sid in result.waiting:
        log.info("%s: change seen; ingesting on the next poll if it is stable", sid)
    for r in result.ingested:
        if r.report is None:
            log.error("%s: ingest ABORTED (%s)", r.source_id, r.aborted)
            continue
        rep = r.report
        log.info(
            "%s: re-ingested: seen=%d written=%d unchanged=%d chunks=%d removed=%d errors=%d",
            r.source_id,
            rep.documents_seen,
            rep.documents_written,
            rep.documents_unchanged,
            rep.chunks_written,
            rep.documents_removed,
            len(rep.errors),
        )
    if result.graph is not None:
        g = result.graph
        log.info(
            "graph rebuilt: entities=%d relations=%d mentions=%d issues=%d",
            g.entities,
            g.relations,
            g.mentions,
            len(g.issues),
        )
    if result.graph_error:
        log.error("graph build failed: %s", result.graph_error)
    if result.proposal is not None:
        p = result.proposal
        if p.written is not None:
            log.info(
                "ontology proposal: %d type(s), %d relation(s) from %d chunk(s) -> %s",
                len(p.types_added),
                len(p.relations_added),
                p.chunks_sent,
                p.written,
            )
        else:
            log.info("ontology proposal: no additions from %d chunk(s)", p.chunks_sent)
    if result.proposal_error:
        log.error("ontology proposal failed: %s", result.proposal_error)
    if result.extraction is not None and (result.extraction.documents or result.extraction.errors):
        x = result.extraction
        log.info(
            "entities from documents: %d document(s) read, %d entities, %d still due",
            x.documents,
            x.entities,
            x.pending,
        )
        for err in x.errors:
            log.warning("entity extraction: %s", err)
    if result.extraction_error:
        log.error("entity extraction failed: %s", result.extraction_error)
    if result.applied is not None:
        a = result.applied
        log.info(
            "ontology updated: %d type(s), %d relation(s) added to %s (previous file: %s)",
            len(a.types_added),
            len(a.relations_added),
            a.path,
            a.backup,
        )
    if result.apply_error:
        log.error("ontology not updated: %s", result.apply_error)

"""ContextService: the one source of truth for access logic.

The FastAPI service, the MCP server, the Gradio UI and the CLI are thin clients
of this class (directly or over HTTP). Identity resolution, permission
filtering, auditing and validation all happen here and nowhere else.

Every call is audited, including denials and errors. If the audit entry cannot
be written, the call fails and nothing is returned (fail closed).
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from typing import TypeVar
from urllib.parse import urlsplit

from open_context.core.answer import build_prompt, parse_reply
from open_context.core.audit import AuditLog
from open_context.core.config import (
    LLMConfig,
    Settings,
    read_runtime_llm,
    with_runtime_llm,
    write_runtime_llm,
)
from open_context.core.embeddings import build_embedder
from open_context.core.feedback import FeedbackStore, FeedbackTargetNotFoundError
from open_context.core.folder_admin import AdminConflictError, AdminRequestError, FolderAdmin
from open_context.core.graph.reader import PgGraphReader
from open_context.core.identity import IdentityDirectory, UnknownUserError
from open_context.core.ingest.activity import INGEST_LOCK_ID
from open_context.core.interfaces import AccessPolicy, DocumentReader, LLMProvider, Retriever
from open_context.core.llm import LLMError, build_llm
from open_context.core.models import (
    AccessOverview,
    AclChange,
    AclChangeResult,
    AclPreview,
    Answer,
    AuditEntry,
    DemoUser,
    DocumentView,
    EntitySearchResults,
    EntityView,
    FeedbackReceipt,
    GraphRelationInfo,
    GraphSchema,
    GraphTypeInfo,
    Identity,
    IngestActivity,
    LLMSettings,
    LLMSettingsUpdate,
    SearchResults,
    SourceStatus,
    UploadRequest,
    UploadResult,
)
from open_context.core.ontology import Ontology, load_ontology
from open_context.core.policy import PrincipalOverlapPolicy
from open_context.core.retrieval.documents import PgDocumentReader
from open_context.core.retrieval.hybrid import HybridRetriever
from open_context.core.retrieval.sources import SourceStatusReader
from open_context.core.store.db import Database

log = logging.getLogger(__name__)
T = TypeVar("T")

_CHANNEL_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
MAX_QUERY_CHARS = 1000
MAX_AUDIT_LIMIT = 200
MAX_ENTITY_K = 50
DEFAULT_ENTITY_K = 10
_ENTITY_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}:[A-Za-z0-9_.-]{1,120}$")


class InvalidRequestError(ValueError):
    """The request is malformed (empty query, bad rating, ...)."""


class NotFoundError(LookupError):
    """The target does not exist or the caller may not see it (indistinguishable)."""


class AnswerUnavailableError(RuntimeError):
    """Answer generation is disabled or the LLM failed. The message is safe to show."""


class ForbiddenError(PermissionError):
    """The caller may not perform this admin action."""


class ConflictError(RuntimeError):
    """The target changed meanwhile or already exists. The message is safe to show."""


__all__ = [
    "AnswerUnavailableError",
    "ConflictError",
    "ContextService",
    "ForbiddenError",
    "InvalidRequestError",
    "NotFoundError",
    "UnknownUserError",
]


def _channel(channel: str) -> str:
    return channel if _CHANNEL_RE.fullmatch(channel) else "unknown"


class ContextService:
    """Facade over identity, policy, retrieval, audit and feedback."""

    def __init__(
        self,
        *,
        settings: Settings,
        directory: IdentityDirectory,
        policy: AccessPolicy,
        retriever: Retriever,
        reader: DocumentReader,
        sources: SourceStatusReader,
        audit: AuditLog,
        feedback: FeedbackStore,
        llm: LLMProvider | None = None,
        graph: PgGraphReader | None = None,
        ontology: Ontology | None = None,
        admin: FolderAdmin | None = None,
        on_close: Callable[[], None] = lambda: None,
        llm_from_settings: bool = False,
    ) -> None:
        self._settings = settings
        self._directory = directory
        self._policy = policy
        self._retriever = retriever
        self._reader = reader
        self._sources = sources
        self._audit = audit
        self._feedback = feedback
        self._llm = llm
        # With llm_from_settings the model follows the Settings tab (D62): it is
        # rebuilt when the runtime file changes. Replaced clients are closed at close().
        self._llm_from_settings = llm_from_settings
        self._llm_mtime = self._runtime_mtime()
        self._retired_llms: list[LLMProvider] = []
        self._graph = graph
        self._ontology = ontology
        self._ontology_mtime = self._ontology_file_mtime() if ontology is not None else None
        self._admin = admin or FolderAdmin(settings, directory)
        self._on_close = on_close

    @classmethod
    def from_settings(cls, settings: Settings, llm: LLMProvider | None = None) -> ContextService:
        """Wire the default Postgres-backed implementation.

        ``llm`` overrides the provider from ``settings.llm`` (tests pass a fake).
        """
        db = Database(settings.database.url)
        from_settings = llm is None
        llm = llm or build_llm(settings.llm)
        ontology = (
            load_ontology(settings.graph.ontology, settings) if settings.graph.ontology else None
        )

        def close() -> None:
            db.close()
            if (llm_close := getattr(llm, "close", None)) is not None:
                llm_close()

        return cls(
            settings=settings,
            directory=IdentityDirectory.from_yaml(settings.identity.directory),
            policy=PrincipalOverlapPolicy(),
            retriever=HybridRetriever(db, build_embedder(settings.embedding), settings.retrieval),
            reader=PgDocumentReader(db),
            sources=SourceStatusReader(db),
            audit=AuditLog(db),
            feedback=FeedbackStore(db),
            llm=llm,
            graph=PgGraphReader(db, report_hidden=settings.retrieval.report_hidden_count),
            ontology=ontology,
            on_close=close,
            llm_from_settings=from_settings,
        )

    def close(self) -> None:
        """Release resources (connection pool)."""
        self._on_close()
        for old in self._retired_llms:
            if (old_close := getattr(old, "close", None)) is not None:
                old_close()

    # -- LLM choice (Settings tab, D62) ---------------------------------------------

    def _runtime_mtime(self) -> int | None:
        try:
            return self._settings.runtime_file.stat().st_mtime_ns
        except OSError:
            return None

    def _current_llm(self) -> LLMProvider | None:
        """The answer model, rebuilt if the Settings tab saved a new choice."""
        if not self._llm_from_settings:
            return self._llm
        mtime = self._runtime_mtime()
        if mtime == self._llm_mtime:
            return self._llm
        self._llm_mtime = mtime
        cfg = with_runtime_llm(self._settings.configured_llm, self._settings.runtime_file)
        if cfg == self._settings.llm:
            return self._llm
        self._settings.llm = cfg
        if self._llm is not None:
            self._retired_llms.append(self._llm)  # may still serve a request in flight
        self._llm = build_llm(cfg)
        log.info("LLM for answers is now %s", self._llm.model_id if self._llm else "off")
        return self._llm

    def _llm_view(self) -> LLMSettings:
        cfg = self._settings.llm
        remote = cfg.provider == "openai" or (
            cfg.provider == "ollama"
            and (urlsplit(cfg.ollama_url).hostname or "") not in ("127.0.0.1", "localhost", "::1")
        )
        return LLMSettings(
            provider=cfg.provider,
            model=cfg.model,
            allow_remote_documents=cfg.allow_remote_documents,
            ollama_url=cfg.ollama_url,
            openai_base_url=cfg.openai_base_url,
            openai_key_env=cfg.openai_api_key_env,
            openai_key_present=bool(os.environ.get(cfg.openai_api_key_env)),
            documents_leave_machine=remote and cfg.allow_remote_documents,
            saved_in_ui=bool(read_runtime_llm(self._settings.runtime_file)),
        )

    def llm_settings(self, user_id: str, channel: str = "api") -> LLMSettings:
        """The LLM settings in effect (admins only; never the API key)."""
        self._current_llm()
        out, base = self._admin_call(user_id, "admin_llm_settings", channel, "", self._llm_view)
        self._audit.record(**base, status="ok")  # type: ignore[arg-type]
        return out

    def set_llm_settings(
        self, user_id: str, update: LLMSettingsUpdate, channel: str = "api"
    ) -> LLMSettings:
        """Save an LLM choice for the API and the watcher (admins only, audited)."""

        def save() -> LLMSettings:
            try:
                LLMConfig.model_validate(
                    {**self._settings.configured_llm.model_dump(), **update.model_dump()}
                )
            except ValueError as e:
                raise AdminRequestError(f"invalid LLM settings: {e}") from None
            write_runtime_llm(self._settings.runtime_file, update.model_dump())
            self._llm_mtime = -1  # force a rebuild now
            self._current_llm()
            return self._llm_view()

        target = f"{update.provider}:{update.model}"
        if update.allow_remote_documents:
            target += " +documents"
        out, base = self._admin_call(user_id, "admin_set_llm_settings", channel, target, save)
        self._audit.record(**base, status="ok")  # type: ignore[arg-type]
        return out

    # -- identity -----------------------------------------------------------------

    def demo_users(self) -> list[DemoUser]:
        """Selectable demo identities. Demo only: this is not authentication."""
        return [
            DemoUser(user_id=u.user_id, display_name=u.display_name, groups=list(u.groups))
            for u in self._directory.list_users()
        ]

    def _resolve(self, user_id: str, action: str, channel: str, **audit_kw: object) -> Identity:
        try:
            return self._directory.resolve(user_id)
        except UnknownUserError:
            self._audit.record(
                user_id=user_id[:100],
                principals=(),
                action=action,
                channel=channel,
                status="unknown_user",
                **audit_kw,  # type: ignore[arg-type]
            )
            raise

    def _timed(self, fn: Callable[[], T]) -> tuple[T, int]:
        t0 = time.perf_counter()
        out = fn()
        return out, int((time.perf_counter() - t0) * 1000)

    # -- operations -----------------------------------------------------------------

    def search(
        self, user_id: str, query: str, k: int | None = None, channel: str = "api"
    ) -> SearchResults:
        """Permission-filtered hybrid search, audited."""
        channel = _channel(channel)
        query = (query or "").strip()
        identity = self._resolve(user_id, "search", channel, query=query[:MAX_QUERY_CHARS])
        principals = self._policy.principals_for(identity)
        base = {
            "user_id": identity.user_id,
            "principals": principals,
            "action": "search",
            "channel": channel,
            "query": query[:MAX_QUERY_CHARS],
        }
        k = self._validated_k(base, query, k, self._settings.retrieval.default_k)
        try:
            results, ms = self._timed(lambda: self._retriever.search(query, principals, k))
        except Exception:
            log.exception("search failed")
            self._audit.record(**base, status="error")  # type: ignore[arg-type]
            raise
        self._audit.record(
            **base,  # type: ignore[arg-type]
            status="ok",
            returned_ids=[h.chunk_id for h in results.hits],
            hidden_count=results.hidden_count,
            duration_ms=ms,
        )
        return results

    def _validated_k(
        self, base: Mapping[str, object], query: str, k: int | None, default: int
    ) -> int:
        """Check query and k; audit and raise ``InvalidRequestError`` if invalid."""
        if not query or len(query) > MAX_QUERY_CHARS:
            self._audit.record(**base, status="invalid")  # type: ignore[arg-type]
            raise InvalidRequestError(f"query must be 1-{MAX_QUERY_CHARS} characters")
        k = default if k is None else k
        if not 1 <= k <= self._settings.retrieval.max_k:
            self._audit.record(**base, status="invalid")  # type: ignore[arg-type]
            raise InvalidRequestError(f"k must be 1-{self._settings.retrieval.max_k}")
        return k

    @property
    def answers_enabled(self) -> bool:
        """True if an LLM is configured for answer generation."""
        return self._current_llm() is not None

    def answer(
        self, user_id: str, query: str, k: int | None = None, channel: str = "api"
    ) -> Answer:
        """Answer ``query`` from the caller's permitted passages only, audited.

        The passages come from the same permission-filtered retrieval as
        ``search``; the LLM receives nothing else. The audit entry records which
        passages were sent to which model (never the prompt or the answer text).
        """
        channel = _channel(channel)
        query = (query or "").strip()
        identity = self._resolve(user_id, "answer", channel, query=query[:MAX_QUERY_CHARS])
        principals = self._policy.principals_for(identity)
        llm = self._current_llm()
        base: dict[str, object] = {
            "user_id": identity.user_id,
            "principals": principals,
            "action": "answer",
            "channel": channel,
            "query": query[:MAX_QUERY_CHARS],
            "target_id": llm.model_id[:200] if llm else None,
        }
        if llm is None:
            self._audit.record(**base, status="llm_disabled")  # type: ignore[arg-type]
            raise AnswerUnavailableError("answer generation is not configured on this server")
        k = self._validated_k(base, query, k, self._settings.llm.max_passages)
        t0 = time.perf_counter()
        try:
            results = self._retriever.search(query, principals, k)
        except Exception:
            log.exception("answer retrieval failed")
            self._audit.record(**base, status="error")  # type: ignore[arg-type]
            raise
        if not results.hits:
            self._audit.record(
                **base,  # type: ignore[arg-type]
                status="no_sources",
                hidden_count=results.hidden_count,
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
            return Answer(
                query=query,
                status="no_sources",
                sources=[],
                model=llm.model_id,
                hidden_count=results.hidden_count,
            )
        prompt = build_prompt(query, results.hits, self._settings.llm.max_context_chars)
        sent = [h.chunk_id for h in prompt.hits]
        try:
            raw = llm.complete(prompt.system, prompt.user)
        except LLMError as e:
            self._audit.record(
                **base,  # type: ignore[arg-type]
                status="llm_error",
                returned_ids=sent,
                hidden_count=results.hidden_count,
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
            raise AnswerUnavailableError(str(e)) from None
        reply = parse_reply(raw, len(prompt.hits))
        self._audit.record(
            **base,  # type: ignore[arg-type]
            status=reply.status if reply.status != "answered" else "ok",
            returned_ids=sent,
            hidden_count=results.hidden_count,
            duration_ms=int((time.perf_counter() - t0) * 1000),
        )
        return Answer(
            query=query,
            status=reply.status,
            text=reply.text,
            cited=reply.cited,
            sources=prompt.hits,
            model=llm.model_id,
            hidden_count=results.hidden_count,
            uses_stale_sources=any(prompt.hits[i - 1].freshness.is_stale for i in reply.cited),
        )

    def get_document(self, user_id: str, document_id: str, channel: str = "api") -> DocumentView:
        """A whole permitted document; ``NotFoundError`` if missing or forbidden."""
        channel = _channel(channel)
        identity = self._resolve(user_id, "get_document", channel, target_id=document_id[:200])
        principals = self._policy.principals_for(identity)
        view, ms = self._timed(lambda: self._reader.get_document(document_id, principals))
        self._audit.record(
            user_id=identity.user_id,
            principals=principals,
            action="get_document",
            channel=channel,
            target_id=document_id[:200],
            status="ok" if view else "not_found",
            returned_ids=[p.chunk_id for p in view.passages] if view else [],
            duration_ms=ms,
        )
        if view is None:
            raise NotFoundError("document not found")
        return view

    def submit_feedback(
        self,
        user_id: str,
        chunk_id: str,
        rating: int,
        comment: str | None = None,
        query: str | None = None,
        channel: str = "api",
    ) -> FeedbackReceipt:
        """Store thumbs up (+1) / down (-1) for a chunk the caller may see."""
        channel = _channel(channel)
        identity = self._resolve(user_id, "submit_feedback", channel, target_id=chunk_id[:200])
        principals = self._policy.principals_for(identity)
        base = {
            "user_id": identity.user_id,
            "principals": principals,
            "action": "submit_feedback",
            "channel": channel,
            "target_id": chunk_id[:200],
            "query": (query or "")[:MAX_QUERY_CHARS] or None,
        }
        try:
            receipt = self._feedback.submit(
                user_id=identity.user_id,
                principals=principals,
                chunk_id=chunk_id,
                rating=rating,
                comment=comment,
                query=base["query"],  # type: ignore[arg-type]
            )
        except FeedbackTargetNotFoundError:
            self._audit.record(**base, status="not_found")  # type: ignore[arg-type]
            raise NotFoundError("result not found") from None
        except ValueError as e:
            self._audit.record(**base, status="invalid")  # type: ignore[arg-type]
            raise InvalidRequestError(str(e)) from None
        self._audit.record(**base, status="ok", returned_ids=[str(receipt.feedback_id)])  # type: ignore[arg-type]
        return receipt

    # -- knowledge graph ----------------------------------------------------------------

    def find_entities(
        self,
        user_id: str,
        query: str,
        type_name: str | None = None,
        k: int | None = None,
        channel: str = "api",
    ) -> EntitySearchResults:
        """Visible graph entities whose label or alias contains ``query``, audited."""
        channel = _channel(channel)
        query = (query or "").strip()
        identity = self._resolve(user_id, "find_entities", channel, query=query[:MAX_QUERY_CHARS])
        principals = self._policy.principals_for(identity)
        base = {
            "user_id": identity.user_id,
            "principals": principals,
            "action": "find_entities",
            "channel": channel,
            "query": query[:MAX_QUERY_CHARS],
            "target_id": (type_name or "")[:64] or None,
        }
        k = DEFAULT_ENTITY_K if k is None else k
        if not query or len(query) > MAX_QUERY_CHARS or not 1 <= k <= MAX_ENTITY_K:
            self._audit.record(**base, status="invalid")  # type: ignore[arg-type]
            raise InvalidRequestError(
                f"query must be 1-{MAX_QUERY_CHARS} characters and k 1-{MAX_ENTITY_K}"
            )
        if self._graph is None:
            results = EntitySearchResults(query=query, type=type_name, entities=[])
            ms = 0
        else:
            graph = self._graph
            try:
                results, ms = self._timed(
                    lambda: graph.find_entities(query, principals, k, type_name or None)
                )
            except Exception:
                log.exception("find_entities failed")
                self._audit.record(**base, status="error")  # type: ignore[arg-type]
                raise
        self._audit.record(
            **base,  # type: ignore[arg-type]
            status="ok",
            returned_ids=[e.id for e in results.entities],
            hidden_count=results.hidden_count,
            duration_ms=ms,
        )
        return results

    def get_entity(self, user_id: str, entity_id: str, channel: str = "api") -> EntityView:
        """A visible entity with its visible relations and mentions; else ``NotFoundError``."""
        channel = _channel(channel)
        identity = self._resolve(user_id, "get_entity", channel, target_id=entity_id[:200])
        principals = self._policy.principals_for(identity)
        base = {
            "user_id": identity.user_id,
            "principals": principals,
            "action": "get_entity",
            "channel": channel,
            "target_id": entity_id[:200],
        }
        view: EntityView | None = None
        ms = 0
        if _ENTITY_ID_RE.fullmatch(entity_id) and self._graph is not None:
            graph = self._graph
            try:
                view, ms = self._timed(lambda: graph.get_entity(entity_id, principals))
            except Exception:
                log.exception("get_entity failed")
                self._audit.record(**base, status="error")  # type: ignore[arg-type]
                raise
        returned: list[str] = []
        if view is not None:
            returned = [
                view.id,
                *(s.document_id for s in view.sources),
                *(r.entity.id for r in view.relations),
                *(m.chunk_id for m in view.mentions),
            ]
        self._audit.record(
            **base,  # type: ignore[arg-type]
            status="ok" if view else "not_found",
            returned_ids=returned,
            hidden_count=(
                (view.hidden_relations or 0) + (view.hidden_mentions or 0)
                if view and view.hidden_relations is not None
                else None
            ),
            duration_ms=ms,
        )
        if view is None:
            raise NotFoundError("entity not found")
        return view

    def _ontology_file_mtime(self) -> int | None:
        path = self._settings.graph.ontology
        try:
            return path.stat().st_mtime_ns if path is not None else None
        except OSError:
            return None

    def _current_ontology(self) -> Ontology | None:
        """The ontology, reloaded if its file changed (e.g. the watcher applied a
        proposal, D60). A file that no longer loads keeps the previous version."""
        path = self._settings.graph.ontology
        if self._ontology is None or path is None:
            return self._ontology
        mtime = self._ontology_file_mtime()
        if mtime is not None and mtime != self._ontology_mtime:
            try:
                self._ontology = load_ontology(path, self._settings)
                self._ontology_mtime = mtime
            except Exception as e:
                log.warning("ontology reload failed (%s); keeping the old one", type(e).__name__)
        return self._ontology

    def graph_schema(self, user_id: str, channel: str = "api") -> GraphSchema:
        """Entity types and relations the caller can see at least one instance of."""
        channel = _channel(channel)
        identity = self._resolve(user_id, "graph_schema", channel)
        principals = self._policy.principals_for(identity)
        types: dict[str, int] = {}
        preds: dict[str, int] = {}
        onto = self._current_ontology()
        if self._graph is not None and onto is not None:
            types, preds = self._graph.visible_counts(principals)
        schema = GraphSchema(
            types=[
                GraphTypeInfo(
                    name=name,
                    description=tdef.description,
                    properties=list(tdef.properties),
                    visible_entities=types[name],
                )
                for name, tdef in (onto.types.items() if onto else [])
                if types.get(name)
            ],
            relations=[
                GraphRelationInfo(
                    name=name,
                    description=rdef.description,
                    domain=rdef.domain,
                    range=rdef.range,
                    cardinality=rdef.cardinality,
                )
                for name, rdef in (onto.relations.items() if onto else [])
                if preds.get(name)
            ],
        )
        self._audit.record(
            user_id=identity.user_id,
            principals=principals,
            action="graph_schema",
            channel=channel,
            status="ok",
            returned_ids=[t.name for t in schema.types] + [r.name for r in schema.relations],
        )
        return schema

    def list_sources(self, user_id: str, channel: str = "api") -> list[SourceStatus]:
        """Sources with counts restricted to documents the caller may read."""
        channel = _channel(channel)
        identity = self._resolve(user_id, "list_sources", channel)
        principals = self._policy.principals_for(identity)
        sources = self._sources.list_sources(principals)
        self._audit.record(
            user_id=identity.user_id,
            principals=principals,
            action="list_sources",
            channel=channel,
            status="ok",
            returned_ids=[s.id for s in sources],
        )
        return sources

    def ingest_activity(self) -> IngestActivity:
        """What ingestion is doing now, if ``debug.ingest_status`` is on (D59).

        Not tied to a caller and not audited, like a health check: the result
        holds a phase, a source id and times, never file names, counts or content.
        """
        if not self._settings.debug.ingest_status:
            return IngestActivity(enabled=False)
        return self._sources.ingest_activity(INGEST_LOCK_ID)

    def list_audit(self, user_id: str, limit: int = 50, channel: str = "api") -> list[AuditEntry]:
        """The caller's own recent audit entries (never anyone else's)."""
        channel = _channel(channel)
        identity = self._resolve(user_id, "list_audit", channel)
        if not 1 <= limit <= MAX_AUDIT_LIMIT:
            raise InvalidRequestError(f"limit must be 1-{MAX_AUDIT_LIMIT}")
        entries = self._audit.list_for_user(identity.user_id, limit)
        self._audit.record(
            user_id=identity.user_id,
            principals=self._policy.principals_for(identity),
            action="list_audit",
            channel=channel,
            status="ok",
            returned_ids=[str(e.id) for e in entries],
        )
        return entries

    # -- admin: adding files and changing access rules --------------------------------
    #
    # Only members of ``settings.admin.group`` may call these. They return file names
    # and rules, never document content. Every call is audited, denials included.

    def _admin_call(
        self, user_id: str, action: str, channel: str, target: str, fn: Callable[[], T]
    ) -> tuple[T, dict[str, object]]:
        channel = _channel(channel)
        target = target[:500]
        identity = self._resolve(user_id, action, channel, target_id=target)
        base: dict[str, object] = {
            "user_id": identity.user_id,
            "principals": self._policy.principals_for(identity),
            "action": action,
            "channel": channel,
            "target_id": target,
        }
        if self._settings.admin.group not in identity.groups:
            self._audit.record(**base, status="forbidden")  # type: ignore[arg-type]
            raise ForbiddenError(
                f"only members of the '{self._settings.admin.group}' group can do this"
            )
        try:
            out, ms = self._timed(fn)
        except AdminRequestError as e:
            self._audit.record(**base, status="invalid")  # type: ignore[arg-type]
            raise InvalidRequestError(str(e)) from None
        except AdminConflictError as e:
            self._audit.record(**base, status="conflict")  # type: ignore[arg-type]
            raise ConflictError(str(e)) from None
        except Exception:
            self._audit.record(**base, status="error")  # type: ignore[arg-type]
            log.exception("%s failed", action)
            raise
        base["duration_ms"] = ms
        return out, base

    def access_overview(self, user_id: str, channel: str = "api") -> AccessOverview:
        """Folders, files and their access rules (admins only; no content)."""
        out, base = self._admin_call(
            user_id, "admin_access_overview", channel, "", self._admin.overview
        )
        ids = [f"{f.source_id}/{f.path}" for f in out.folders][:500]
        self._audit.record(**base, status="ok", returned_ids=ids)  # type: ignore[arg-type]
        return out

    def preview_acl(self, user_id: str, change: AclChange, channel: str = "api") -> AclPreview:
        """Who would gain or lose access if ``change`` were saved (admins only)."""
        out, base = self._admin_call(
            user_id,
            "admin_preview_acl",
            channel,
            f"{change.source_id}/{change.folder}",
            lambda: self._admin.preview(change),
        )
        self._audit.record(**base, status="ok", returned_ids=[c.user_id for c in out.changes])  # type: ignore[arg-type]
        return out

    def set_acl(self, user_id: str, change: AclChange, channel: str = "api") -> AclChangeResult:
        """Save ``change`` to the folder's ``_acl.yaml`` (admins only, audited, backed up)."""
        (preview, version, backup), base = self._admin_call(
            user_id,
            "admin_set_acl",
            channel,
            f"{change.source_id}/{change.folder}",
            lambda: self._admin.apply(change),
        )
        self._audit.record(**base, status="ok", returned_ids=[c.user_id for c in preview.changes])  # type: ignore[arg-type]
        log.info(
            "access rules changed by %s for %s/%s", base["user_id"], change.source_id, change.folder
        )
        return AclChangeResult(preview=preview, version=version, backup=backup)

    def upload(self, user_id: str, req: UploadRequest, channel: str = "api") -> UploadResult:
        """Store a new file in a folder source (admins only). Never overwrites."""
        folder = req.folder.strip().strip("/")
        target = "/".join(p for p in (req.source_id, folder, req.filename) if p)
        out, base = self._admin_call(
            user_id, "admin_upload", channel, target, lambda: self._admin.upload(req)
        )
        self._audit.record(**base, status="ok", returned_ids=[out.path])  # type: ignore[arg-type]
        log.info("file added by %s: %s/%s", base["user_id"], out.source_id, out.path)
        return out

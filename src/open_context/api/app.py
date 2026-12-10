"""FastAPI service: a thin HTTP layer over ``ContextService``.

No access, retrieval or audit logic lives here. Each route reads the caller from
the ``X-OC-User`` header (demo identity, NOT authentication), calls the service,
and maps service exceptions to HTTP status codes.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from open_context.core.config import Settings, load_settings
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
    GraphSchema,
    IngestActivity,
    LLMSettings,
    LLMSettingsUpdate,
    SearchResults,
    SourceStatus,
    UploadRequest,
    UploadResult,
)
from open_context.core.service import (
    AnswerUnavailableError,
    ConflictError,
    ContextService,
    ForbiddenError,
    InvalidRequestError,
    NotFoundError,
    UnknownUserError,
)
from open_context.net import trusted_host_list

log = logging.getLogger(__name__)

USER_HEADER = "X-OC-User"
CLIENT_HEADER = "X-OC-Client"


class SearchRequest(BaseModel):
    """Body of ``POST /v1/search``."""

    query: str = Field(min_length=1, max_length=1000)
    k: int | None = Field(default=None, ge=1, le=50)


class AnswerRequest(BaseModel):
    """Body of ``POST /v1/answer``."""

    query: str = Field(min_length=1, max_length=1000)
    k: int | None = Field(default=None, ge=1, le=20)


class EntitySearchRequest(BaseModel):
    """Body of ``POST /v1/entities/search``."""

    query: str = Field(min_length=1, max_length=1000)
    type: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    k: int | None = Field(default=None, ge=1, le=50)


class FeedbackRequest(BaseModel):
    """Body of ``POST /v1/feedback``."""

    chunk_id: str = Field(min_length=1, max_length=200)
    rating: Literal["up", "down"]
    comment: str | None = Field(default=None, max_length=2000)
    query: str | None = Field(default=None, max_length=1000)


class Caller(BaseModel):
    """Who is calling (demo) and through which client (informational only)."""

    user_id: str
    channel: str


def get_caller(
    x_oc_user: Annotated[str | None, Header(alias=USER_HEADER)] = None,
    x_oc_client: Annotated[str | None, Header(alias=CLIENT_HEADER)] = None,
) -> Caller:
    """Read the demo identity. Groups are never taken from the request."""
    if not x_oc_user:
        raise HTTPException(status_code=401, detail=f"missing {USER_HEADER} header")
    return Caller(user_id=x_oc_user.strip(), channel=(x_oc_client or "api").strip().lower())


def get_service(request: Request) -> ContextService:
    """The app's single ContextService instance."""
    svc: ContextService = request.app.state.service
    return svc


Svc = Annotated[ContextService, Depends(get_service)]
Who = Annotated[Caller, Depends(get_caller)]


def create_app(
    settings: Settings | None = None,
    service_factory: Callable[[Settings], ContextService] = ContextService.from_settings,
) -> FastAPI:
    """Build the app. Tests pass explicit settings; production reads OC_CONFIG."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg = settings or load_settings()
        app.state.service = service_factory(cfg)
        try:
            yield
        finally:
            app.state.service.close()

    app = FastAPI(
        title="Open Context API",
        version="0.1.0",
        description="Permission-aware context retrieval. Identity via the X-OC-User header "
        "is a DEMO identity, not authentication.",
        lifespan=lifespan,
    )
    # Reject unexpected Host headers (DNS rebinding); see open_context.net.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_host_list())

    @app.exception_handler(UnknownUserError)
    async def _unknown_user(_: Request, __: UnknownUserError) -> JSONResponse:
        return JSONResponse(status_code=401, content={"detail": "unknown demo user"})

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(InvalidRequestError)
    async def _invalid(_: Request, exc: InvalidRequestError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(AnswerUnavailableError)
    async def _answer_unavailable(_: Request, exc: AnswerUnavailableError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(ForbiddenError)
    async def _forbidden(_: Request, exc: ForbiddenError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def _conflict(_: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error", exc_info=exc)
        return JSONResponse(status_code=500, content={"detail": "internal error"})

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/status/ingest", response_model=IngestActivity)
    def ingest_status(svc: Svc) -> IngestActivity:
        """What ingestion is doing now (debug aid; ``enabled`` is false unless
        ``debug.ingest_status`` is on). No file names, counts or content."""
        return svc.ingest_activity()

    @app.get("/v1/demo-users", response_model=list[DemoUser])
    def demo_users(svc: Svc) -> list[DemoUser]:
        """Demo identities for the UI selector. Not authentication."""
        return svc.demo_users()

    @app.post("/v1/search", response_model=SearchResults)
    def search(body: SearchRequest, svc: Svc, who: Who) -> SearchResults:
        """Permission-filtered hybrid search with citations and freshness."""
        return svc.search(who.user_id, body.query, body.k, channel=who.channel)

    @app.post("/v1/answer", response_model=Answer)
    def answer(body: AnswerRequest, svc: Svc, who: Who) -> Answer:
        """An LLM answer generated only from passages the caller may read, with
        numbered citations. 503 if answer generation is off or the LLM failed."""
        return svc.answer(who.user_id, body.query, body.k, channel=who.channel)

    @app.get("/v1/documents/{document_id}", response_model=DocumentView)
    def get_document(document_id: str, svc: Svc, who: Who) -> DocumentView:
        """A whole document; 404 if it does not exist or the caller may not see it."""
        return svc.get_document(who.user_id, document_id, channel=who.channel)

    @app.post("/v1/feedback", response_model=FeedbackReceipt, status_code=201)
    def feedback(body: FeedbackRequest, svc: Svc, who: Who) -> FeedbackReceipt:
        """Thumbs up/down (+ optional comment) on a result the caller can see."""
        return svc.submit_feedback(
            who.user_id,
            body.chunk_id,
            1 if body.rating == "up" else -1,
            body.comment,
            body.query,
            channel=who.channel,
        )

    @app.post("/v1/entities/search", response_model=EntitySearchResults)
    def find_entities(body: EntitySearchRequest, svc: Svc, who: Who) -> EntitySearchResults:
        """Knowledge-graph entities whose label or alias contains the query; only those
        the caller may see (all their source documents readable), plus a hidden count."""
        return svc.find_entities(who.user_id, body.query, body.type, body.k, channel=who.channel)

    @app.get("/v1/entities/{entity_id}", response_model=EntityView)
    def get_entity(entity_id: str, svc: Svc, who: Who) -> EntityView:
        """An entity with its properties, sources, relations and mentions, filtered for
        the caller; 404 if it does not exist or the caller may not see it."""
        return svc.get_entity(who.user_id, entity_id, channel=who.channel)

    @app.get("/v1/graph/schema", response_model=GraphSchema)
    def graph_schema(svc: Svc, who: Who) -> GraphSchema:
        """Entity types and relations the caller can see at least one instance of."""
        return svc.graph_schema(who.user_id, channel=who.channel)

    @app.get("/v1/sources", response_model=list[SourceStatus])
    def sources(svc: Svc, who: Who) -> list[SourceStatus]:
        """Sources with document counts limited to what the caller may read."""
        return svc.list_sources(who.user_id, channel=who.channel)

    @app.get("/v1/audit", response_model=list[AuditEntry])
    def audit(
        svc: Svc, who: Who, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> list[AuditEntry]:
        """The caller's own recent audit entries."""
        return svc.list_audit(who.user_id, limit, channel=who.channel)

    # -- admin (members of admin.group only; file names and rules, never content) ----

    @app.get("/v1/admin/access", response_model=AccessOverview)
    def admin_access(svc: Svc, who: Who) -> AccessOverview:
        """Folders, files and who may read them."""
        return svc.access_overview(who.user_id, channel=who.channel)

    @app.post("/v1/admin/access/preview", response_model=AclPreview)
    def admin_preview(body: AclChange, svc: Svc, who: Who) -> AclPreview:
        """Who would gain or lose access with this change. Saves nothing."""
        return svc.preview_acl(who.user_id, body, channel=who.channel)

    @app.put("/v1/admin/access", response_model=AclChangeResult)
    def admin_set_access(body: AclChange, svc: Svc, who: Who) -> AclChangeResult:
        """Save a folder's access rules (409 if they changed since ``version``)."""
        return svc.set_acl(who.user_id, body, channel=who.channel)

    @app.post("/v1/admin/upload", response_model=UploadResult, status_code=201)
    def admin_upload(body: UploadRequest, svc: Svc, who: Who) -> UploadResult:
        """Add one new file (never overwrites; 409 if the name exists)."""
        return svc.upload(who.user_id, body, channel=who.channel)

    @app.get("/v1/admin/settings/llm", response_model=LLMSettings)
    def admin_llm_settings(svc: Svc, who: Who) -> LLMSettings:
        """The LLM in use for answers, proposals and extraction (never the API key)."""
        return svc.llm_settings(who.user_id, channel=who.channel)

    @app.put("/v1/admin/settings/llm", response_model=LLMSettings)
    def admin_set_llm_settings(body: LLMSettingsUpdate, svc: Svc, who: Who) -> LLMSettings:
        """Switch the LLM (Ollama, OpenAI or off); the watcher follows on its next check."""
        return svc.set_llm_settings(who.user_id, body, channel=who.channel)

    return app

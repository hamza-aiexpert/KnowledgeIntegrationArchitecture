"""HTTP clients for the Open Context API (used by the MCP server and the UI).

These are transport adapters only: they send the caller's demo identity and
parse responses into the core's data models. No access logic lives here.
"""

from __future__ import annotations

from typing import Any, Literal, TypeVar
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter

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

M = TypeVar("M")


class ApiError(Exception):
    """Base class; ``str(err)`` is safe to show to a user or agent."""


class ApiAuthError(ApiError):
    """401: missing or unknown demo identity."""


class ApiNotFoundError(ApiError):
    """404: not found or not permitted (indistinguishable by design)."""


class ApiInvalidRequestError(ApiError):
    """422: the request was rejected as invalid."""


class ApiUnavailableError(ApiError):
    """503: answer generation is off or the LLM failed (message is safe to show)."""


class ApiForbiddenError(ApiError):
    """403: the caller may not do this (admin actions)."""


class ApiConflictError(ApiError):
    """409: the target changed meanwhile or already exists."""


def _raise_for(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    detail = "request failed"
    try:
        body = resp.json()
        if isinstance(body, dict) and isinstance(body.get("detail"), str):
            detail = body["detail"]
        elif resp.status_code == 422:
            detail = "invalid request"
    except ValueError:
        pass
    if resp.status_code == 401:
        raise ApiAuthError(detail)
    if resp.status_code == 403:
        raise ApiForbiddenError(detail)
    if resp.status_code == 404:
        raise ApiNotFoundError(detail)
    if resp.status_code == 409:
        raise ApiConflictError(detail)
    if resp.status_code == 422:
        raise ApiInvalidRequestError(detail)
    if resp.status_code == 503:
        raise ApiUnavailableError(detail)
    raise ApiError(f"Open Context API error ({resp.status_code})")


def _parse(adapter: TypeAdapter[M], resp: httpx.Response) -> M:
    _raise_for(resp)
    return adapter.validate_python(resp.json())


_SEARCH = TypeAdapter(SearchResults)
_DOC = TypeAdapter(DocumentView)
_ANSWER = TypeAdapter(Answer)
ANSWER_TIMEOUT_S = 300.0
"""Answers wait for the LLM, which can take minutes on a CPU."""
_RECEIPT = TypeAdapter(FeedbackReceipt)
_SOURCES = TypeAdapter(list[SourceStatus])
_AUDIT = TypeAdapter(list[AuditEntry])
_USERS = TypeAdapter(list[DemoUser])
_ACTIVITY = TypeAdapter(IngestActivity)
_ENTITIES = TypeAdapter(EntitySearchResults)
_ENTITY = TypeAdapter(EntityView)
_SCHEMA = TypeAdapter(GraphSchema)
_OVERVIEW = TypeAdapter(AccessOverview)
_PREVIEW = TypeAdapter(AclPreview)
_ACL_RESULT = TypeAdapter(AclChangeResult)
_UPLOAD = TypeAdapter(UploadResult)
_LLM_SETTINGS = TypeAdapter(LLMSettings)
UPLOAD_TIMEOUT_S = 120.0


def _entity_body(query: str, type_name: str | None, k: int | None) -> dict[str, Any]:
    body: dict[str, Any] = {"query": query}
    if type_name:
        body["type"] = type_name
    if k is not None:
        body["k"] = k
    return body


def _headers(caller: str, client_name: str) -> dict[str, str]:
    return {"X-OC-User": caller, "X-OC-Client": client_name}


def _feedback_body(
    chunk_id: str, rating: Literal["up", "down"], comment: str | None, query: str | None
) -> dict[str, Any]:
    return {"chunk_id": chunk_id, "rating": rating, "comment": comment, "query": query}


class AsyncOpenContextClient:
    """Async client (used by the MCP server)."""

    def __init__(self, http: httpx.AsyncClient, client_name: str = "mcp") -> None:
        self._http = http
        self._name = client_name

    async def search(self, caller: str, query: str, k: int | None = None) -> SearchResults:
        """POST /v1/search."""
        body: dict[str, Any] = {"query": query, **({"k": k} if k is not None else {})}
        r = await self._http.post("/v1/search", json=body, headers=_headers(caller, self._name))
        return _parse(_SEARCH, r)

    async def answer(self, caller: str, query: str, k: int | None = None) -> Answer:
        """POST /v1/answer."""
        body: dict[str, Any] = {"query": query, **({"k": k} if k is not None else {})}
        r = await self._http.post(
            "/v1/answer",
            json=body,
            headers=_headers(caller, self._name),
            timeout=ANSWER_TIMEOUT_S,
        )
        return _parse(_ANSWER, r)

    async def get_document(self, caller: str, document_id: str) -> DocumentView:
        """GET /v1/documents/{id}."""
        r = await self._http.get(
            f"/v1/documents/{quote(document_id, safe='')}",
            headers=_headers(caller, self._name),
        )
        return _parse(_DOC, r)

    async def submit_feedback(
        self,
        caller: str,
        chunk_id: str,
        rating: Literal["up", "down"],
        comment: str | None = None,
        query: str | None = None,
    ) -> FeedbackReceipt:
        """POST /v1/feedback."""
        r = await self._http.post(
            "/v1/feedback",
            json=_feedback_body(chunk_id, rating, comment, query),
            headers=_headers(caller, self._name),
        )
        return _parse(_RECEIPT, r)

    async def find_entities(
        self, caller: str, query: str, type_name: str | None = None, k: int | None = None
    ) -> EntitySearchResults:
        """POST /v1/entities/search."""
        r = await self._http.post(
            "/v1/entities/search",
            json=_entity_body(query, type_name, k),
            headers=_headers(caller, self._name),
        )
        return _parse(_ENTITIES, r)

    async def get_entity(self, caller: str, entity_id: str) -> EntityView:
        """GET /v1/entities/{id}."""
        r = await self._http.get(
            f"/v1/entities/{quote(entity_id, safe='')}", headers=_headers(caller, self._name)
        )
        return _parse(_ENTITY, r)

    async def graph_schema(self, caller: str) -> GraphSchema:
        """GET /v1/graph/schema."""
        r = await self._http.get("/v1/graph/schema", headers=_headers(caller, self._name))
        return _parse(_SCHEMA, r)


class OpenContextClient:
    """Synchronous client (used by the Gradio UI)."""

    def __init__(self, http: httpx.Client, client_name: str = "ui") -> None:
        self._http = http
        self._name = client_name

    def demo_users(self) -> list[DemoUser]:
        """GET /v1/demo-users."""
        return _parse(_USERS, self._http.get("/v1/demo-users"))

    def ingest_activity(self) -> IngestActivity:
        """GET /v1/status/ingest."""
        return _parse(_ACTIVITY, self._http.get("/v1/status/ingest"))

    def search(self, caller: str, query: str, k: int | None = None) -> SearchResults:
        """POST /v1/search."""
        body: dict[str, Any] = {"query": query, **({"k": k} if k is not None else {})}
        r = self._http.post("/v1/search", json=body, headers=_headers(caller, self._name))
        return _parse(_SEARCH, r)

    def answer(self, caller: str, query: str, k: int | None = None) -> Answer:
        """POST /v1/answer."""
        body: dict[str, Any] = {"query": query, **({"k": k} if k is not None else {})}
        r = self._http.post(
            "/v1/answer",
            json=body,
            headers=_headers(caller, self._name),
            timeout=ANSWER_TIMEOUT_S,
        )
        return _parse(_ANSWER, r)

    def get_document(self, caller: str, document_id: str) -> DocumentView:
        """GET /v1/documents/{id}."""
        r = self._http.get(
            f"/v1/documents/{quote(document_id, safe='')}",
            headers=_headers(caller, self._name),
        )
        return _parse(_DOC, r)

    def submit_feedback(
        self,
        caller: str,
        chunk_id: str,
        rating: Literal["up", "down"],
        comment: str | None = None,
        query: str | None = None,
    ) -> FeedbackReceipt:
        """POST /v1/feedback."""
        r = self._http.post(
            "/v1/feedback",
            json=_feedback_body(chunk_id, rating, comment, query),
            headers=_headers(caller, self._name),
        )
        return _parse(_RECEIPT, r)

    def find_entities(
        self, caller: str, query: str, type_name: str | None = None, k: int | None = None
    ) -> EntitySearchResults:
        """POST /v1/entities/search."""
        r = self._http.post(
            "/v1/entities/search",
            json=_entity_body(query, type_name, k),
            headers=_headers(caller, self._name),
        )
        return _parse(_ENTITIES, r)

    def get_entity(self, caller: str, entity_id: str) -> EntityView:
        """GET /v1/entities/{id}."""
        r = self._http.get(
            f"/v1/entities/{quote(entity_id, safe='')}", headers=_headers(caller, self._name)
        )
        return _parse(_ENTITY, r)

    def graph_schema(self, caller: str) -> GraphSchema:
        """GET /v1/graph/schema."""
        return _parse(
            _SCHEMA, self._http.get("/v1/graph/schema", headers=_headers(caller, self._name))
        )

    def sources(self, caller: str) -> list[SourceStatus]:
        """GET /v1/sources."""
        return _parse(_SOURCES, self._http.get("/v1/sources", headers=_headers(caller, self._name)))

    def audit(self, caller: str, limit: int = 50) -> list[AuditEntry]:
        """GET /v1/audit."""
        r = self._http.get(
            "/v1/audit", params={"limit": limit}, headers=_headers(caller, self._name)
        )
        return _parse(_AUDIT, r)

    # -- admin ----------------------------------------------------------------------

    def access_overview(self, caller: str) -> AccessOverview:
        """GET /v1/admin/access."""
        r = self._http.get("/v1/admin/access", headers=_headers(caller, self._name))
        return _parse(_OVERVIEW, r)

    def preview_acl(self, caller: str, change: AclChange) -> AclPreview:
        """POST /v1/admin/access/preview."""
        r = self._http.post(
            "/v1/admin/access/preview",
            json=change.model_dump(mode="json"),
            headers=_headers(caller, self._name),
        )
        return _parse(_PREVIEW, r)

    def set_acl(self, caller: str, change: AclChange) -> AclChangeResult:
        """PUT /v1/admin/access."""
        r = self._http.put(
            "/v1/admin/access",
            json=change.model_dump(mode="json"),
            headers=_headers(caller, self._name),
        )
        return _parse(_ACL_RESULT, r)

    def upload(self, caller: str, req: UploadRequest) -> UploadResult:
        """POST /v1/admin/upload."""
        r = self._http.post(
            "/v1/admin/upload",
            json=req.model_dump(mode="json"),
            headers=_headers(caller, self._name),
            timeout=UPLOAD_TIMEOUT_S,
        )
        return _parse(_UPLOAD, r)

    def llm_settings(self, caller: str) -> LLMSettings:
        """GET /v1/admin/settings/llm."""
        r = self._http.get("/v1/admin/settings/llm", headers=_headers(caller, self._name))
        return _parse(_LLM_SETTINGS, r)

    def set_llm_settings(self, caller: str, update: LLMSettingsUpdate) -> LLMSettings:
        """PUT /v1/admin/settings/llm."""
        r = self._http.put(
            "/v1/admin/settings/llm",
            json=update.model_dump(mode="json"),
            headers=_headers(caller, self._name),
        )
        return _parse(_LLM_SETTINGS, r)


__all__ = [
    "ApiAuthError",
    "ApiConflictError",
    "ApiError",
    "ApiForbiddenError",
    "ApiInvalidRequestError",
    "ApiNotFoundError",
    "ApiUnavailableError",
    "AsyncOpenContextClient",
    "OpenContextClient",
]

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
    Answer,
    AuditEntry,
    DemoUser,
    DocumentView,
    FeedbackReceipt,
    SearchResults,
    SourceStatus,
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
    if resp.status_code == 404:
        raise ApiNotFoundError(detail)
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


class OpenContextClient:
    """Synchronous client (used by the Gradio UI)."""

    def __init__(self, http: httpx.Client, client_name: str = "ui") -> None:
        self._http = http
        self._name = client_name

    def demo_users(self) -> list[DemoUser]:
        """GET /v1/demo-users."""
        return _parse(_USERS, self._http.get("/v1/demo-users"))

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

    def sources(self, caller: str) -> list[SourceStatus]:
        """GET /v1/sources."""
        return _parse(_SOURCES, self._http.get("/v1/sources", headers=_headers(caller, self._name)))

    def audit(self, caller: str, limit: int = 50) -> list[AuditEntry]:
        """GET /v1/audit."""
        r = self._http.get(
            "/v1/audit", params={"limit": limit}, headers=_headers(caller, self._name)
        )
        return _parse(_AUDIT, r)


__all__ = [
    "ApiAuthError",
    "ApiError",
    "ApiInvalidRequestError",
    "ApiNotFoundError",
    "ApiUnavailableError",
    "AsyncOpenContextClient",
    "OpenContextClient",
]

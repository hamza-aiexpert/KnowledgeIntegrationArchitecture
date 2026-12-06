"""Open Context MCP server (official MCP Python SDK v2, ``MCPServer``).

A thin client of the Open Context HTTP API: every tool forwards the caller's
demo identity and arguments to the API, then returns the API's response as
structured content. Permission filtering, auditing and validation all happen in
the core service behind the API, never here.

Run:  oc mcp --transport stdio            (for local agent hosts)
      oc mcp --transport streamable-http  (network; default http://127.0.0.1:8001/mcp)
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from open_context.api_client import (
    ApiAuthError,
    ApiError,
    ApiInvalidRequestError,
    ApiNotFoundError,
    ApiUnavailableError,
    AsyncOpenContextClient,
)
from open_context.net import mcp_transport_security

log = logging.getLogger(__name__)

INSTRUCTIONS = """\
Open Context gives permission-aware access to company knowledge.
Every tool takes `caller`: the demo user id the request is made for (demo identity,
NOT authentication). Results contain only what that user may see.
Always cite results using `citation.label` and mention when `freshness.is_stale` is true.
`hidden_count` says how many top results were withheld by access rules; never try to
work around it.
For questions about how things relate (which customer a contract is with, who manages
an account, which documents mention a product), use the knowledge-graph tools:
`graph_schema`, then `find_entities`, then `get_entity` (follow relations by entity id).
"""

Caller = Annotated[str, Field(description="Demo user id to act as, e.g. 'alice'.")]


def _tool_error(e: ApiError) -> ToolError:
    if isinstance(e, ApiAuthError):
        return ToolError("unknown demo user (pass a valid `caller`)")
    if isinstance(e, ApiNotFoundError):
        return ToolError(f"not found: {e}")
    if isinstance(e, ApiInvalidRequestError):
        return ToolError(f"invalid request: {e}")
    if isinstance(e, ApiUnavailableError):
        return ToolError(f"answer unavailable: {e}")
    return ToolError("Open Context API error; try again later")


def create_mcp_server(
    client_factory: Callable[[], AsyncIterator[AsyncOpenContextClient]],
) -> MCPServer:
    """Build the MCP server. ``client_factory`` yields an API client per tool call."""
    client_cm = asynccontextmanager(client_factory)
    mcp = MCPServer(
        name="open-context",
        title="Open Context",
        version="0.1.0",
        instructions=INSTRUCTIONS,
    )

    @mcp.tool(
        description="Search company knowledge as `caller`. Returns permitted passages, each "
        "with a citation (source, document, page/heading) and freshness (modified, ingested, "
        "is_stale), plus hidden_count: how many top results access rules withheld."
    )
    async def search(
        caller: Caller,
        query: Annotated[str, Field(min_length=1, max_length=1000)],
        k: Annotated[int, Field(ge=1, le=50, description="Max results.")] = 8,
    ) -> dict[str, Any]:
        async with client_cm() as api:
            try:
                return (await api.search(caller, query, k)).model_dump(mode="json")
            except ApiError as e:
                raise _tool_error(e) from None

    @mcp.tool(
        description="Answer a question as `caller` with the server's local LLM, using only "
        "passages `caller` may see. Returns `status` ('answered', 'no_answer', 'uncited', "
        "'no_sources'), `text` with [n] markers, and `sources`: the numbered passages the "
        "model read, each with citation and freshness. Prefer `search` if you will write "
        "the answer yourself."
    )
    async def answer(
        caller: Caller,
        question: Annotated[str, Field(min_length=1, max_length=1000)],
        k: Annotated[int, Field(ge=1, le=20, description="Max passages to use.")] = 6,
    ) -> dict[str, Any]:
        async with client_cm() as api:
            try:
                return (await api.answer(caller, question, k)).model_dump(mode="json")
            except ApiError as e:
                raise _tool_error(e) from None

    @mcp.tool(
        description="List the knowledge-graph entity types (with property names) and "
        "relations that `caller` can see at least one instance of."
    )
    async def graph_schema(caller: Caller) -> dict[str, Any]:
        async with client_cm() as api:
            try:
                return (await api.graph_schema(caller)).model_dump(mode="json")
            except ApiError as e:
                raise _tool_error(e) from None

    @mcp.tool(
        description="Find knowledge-graph entities (e.g. products, customers, contracts) "
        "whose name or alias contains `query`, optionally of one `type`. Returns entity ids "
        "for `get_entity`, plus hidden_count: matches `caller` may not see."
    )
    async def find_entities(
        caller: Caller,
        query: Annotated[str, Field(min_length=1, max_length=1000)],
        type: Annotated[
            str | None, Field(default=None, description="Entity type, e.g. 'Customer'.")
        ] = None,
        k: Annotated[int, Field(ge=1, le=50, description="Max entities.")] = 10,
    ) -> dict[str, Any]:
        async with client_cm() as api:
            try:
                return (await api.find_entities(caller, query, type, k)).model_dump(mode="json")
            except ApiError as e:
                raise _tool_error(e) from None

    @mcp.tool(
        description="Get one knowledge-graph entity by id: typed properties, the source "
        "documents it was built from (with freshness), its relations to other entities "
        "(follow them with get_entity) and passages that mention it (with citations). "
        "'not found' also means 'not permitted'; hidden_relations/hidden_mentions are counts "
        "of items withheld by access rules."
    )
    async def get_entity(
        caller: Caller,
        entity_id: Annotated[str, Field(min_length=1, max_length=200)],
    ) -> dict[str, Any]:
        async with client_cm() as api:
            try:
                return (await api.get_entity(caller, entity_id)).model_dump(mode="json")
            except ApiError as e:
                raise _tool_error(e) from None

    @mcp.tool(
        description="Fetch a whole document (all passages `caller` may see, in order) by "
        "`document_id` from a search result. 'not found' also means 'not permitted'."
    )
    async def get_document(
        caller: Caller,
        document_id: Annotated[str, Field(min_length=1, max_length=200)],
    ) -> dict[str, Any]:
        async with client_cm() as api:
            try:
                return (await api.get_document(caller, document_id)).model_dump(mode="json")
            except ApiError as e:
                raise _tool_error(e) from None

    @mcp.tool(
        description="Rate a search result (by its `chunk_id`) 'up' or 'down', with an "
        "optional comment, e.g. when a passage is wrong or outdated."
    )
    async def submit_feedback(
        caller: Caller,
        chunk_id: Annotated[str, Field(min_length=1, max_length=200)],
        rating: Literal["up", "down"],
        comment: Annotated[str | None, Field(max_length=2000)] = None,
        query: Annotated[str | None, Field(max_length=1000)] = None,
    ) -> dict[str, Any]:
        async with client_cm() as api:
            try:
                receipt = await api.submit_feedback(caller, chunk_id, rating, comment, query)
                return receipt.model_dump(mode="json")
            except ApiError as e:
                raise _tool_error(e) from None

    return mcp


def http_client_factory(
    api_url: str, timeout: float = 30.0
) -> Callable[[], AsyncIterator[AsyncOpenContextClient]]:
    """A factory producing an API client bound to ``api_url``."""

    async def factory() -> AsyncIterator[AsyncOpenContextClient]:
        async with httpx.AsyncClient(base_url=api_url, timeout=timeout) as http:
            yield AsyncOpenContextClient(http, client_name="mcp")

    return factory


def run(
    api_url: str,
    transport: Literal["stdio", "streamable-http"],
    host: str = "127.0.0.1",
    port: int = 8001,
) -> None:
    """Run the MCP server against the API at ``api_url``."""
    server = create_mcp_server(http_client_factory(api_url))
    if transport == "stdio":
        server.run("stdio")
    else:
        # Always on, also when bound to 0.0.0.0 in a container (see open_context.net).
        server.run(
            "streamable-http", host=host, port=port, transport_security=mcp_transport_security()
        )

"""MCP server, end to end in-process:

MCP Client -> MCPServer tools -> httpx (ASGI) -> FastAPI -> ContextService -> Postgres.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import anyio
import httpx
import psycopg
import pytest
from mcp.client.client import Client
from mcp.server.mcpserver import MCPServer

from open_context.api.app import create_app
from open_context.api_client import AsyncOpenContextClient
from open_context.core.config import Settings
from open_context.core.ingest.pipeline import document_id
from open_context.core.service import ContextService
from open_context.mcp_server.server import create_mcp_server

pytestmark = pytest.mark.integration
FALCON = document_id("company-docs", "file://company-docs/exec/acquisition_plan_project_falcon.md")
FORBIDDEN_TO_DAVE = [
    "OC-CANARY-POSTMORTEM-ENG",
    "OC-CANARY-SALARY-BANDS",
    "OC-CANARY-HR-INVESTIGATIONS",
    "OC-CANARY-BUDGET-2027",
    "OC-CANARY-PROJECT-FALCON",
    "OC-CANARY-NO-ACL",
]


def _server(service: ContextService, settings: Settings) -> MCPServer:
    app = create_app(settings, service_factory=lambda _: service)
    app.state.service = service  # ASGITransport does not run the lifespan

    async def factory() -> AsyncIterator[AsyncOpenContextClient]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as http:
            yield AsyncOpenContextClient(http, client_name="mcp")

    return create_mcp_server(factory)


@pytest.fixture
def server(service: ContextService, settings: Settings) -> MCPServer:
    return _server(service, settings)


@pytest.fixture
def answer_server(answer_service: ContextService, settings: Settings) -> MCPServer:
    return _server(answer_service, settings)


def call(server: MCPServer, tool: str, args: dict[str, Any]) -> tuple[bool, Any, str]:
    """Call a tool; return (is_error, structured_content, raw text of all content)."""

    async def go() -> tuple[bool, Any, str]:
        async with Client(server) as c:
            r = await c.call_tool(tool, args)
            text = "".join(getattr(part, "text", "") for part in r.content)
            raw = text + json.dumps(r.structured_content or {})
            return bool(r.is_error), r.structured_content, raw

    return anyio.run(go)


def test_tools_are_listed_and_require_caller(server: MCPServer) -> None:
    async def go() -> dict[str, list[str]]:
        async with Client(server) as c:
            tools = (await c.list_tools()).tools
            return {t.name: list(t.input_schema.get("required", [])) for t in tools}

    required = anyio.run(go)
    assert set(required) == {
        "search",
        "answer",
        "get_document",
        "submit_feedback",
        "graph_schema",
        "find_entities",
        "get_entity",
    }
    assert all("caller" in req for req in required.values())


def test_search_returns_citations_and_freshness(server: MCPServer) -> None:
    err, data, _ = call(server, "search", {"caller": "carol", "query": "Project Falcon", "k": 5})
    assert not err and data["hits"]
    assert data["hits"][0]["citation"]["source_uri"].endswith("acquisition_plan_project_falcon.md")
    for h in data["hits"]:
        assert h["citation"]["label"] and h["citation"]["source_id"] == "company-docs"
        assert h["freshness"]["source_modified_at"] and h["freshness"]["ingested_at"]
        assert "is_stale" in h["freshness"]
    assert isinstance(data["hidden_count"], int)


@pytest.mark.parametrize("canary", FORBIDDEN_TO_DAVE)
def test_mcp_never_returns_forbidden_content(server: MCPServer, canary: str) -> None:
    """Both the text and the structured part of the tool result are checked.

    The only field allowed to contain the canary is `query`, which echoes the
    caller's own input; everything else must be free of it.
    """

    async def go() -> tuple[bool, list[dict[str, Any]]]:
        async with Client(server) as c:
            r = await c.call_tool("search", {"caller": "dave", "query": canary, "k": 50})
            texts = [json.loads(p.text) for p in r.content if getattr(p, "text", None)]
            return bool(r.is_error), [*texts, r.structured_content or {}]

    err, payloads = anyio.run(go)
    assert not err and len(payloads) == 2
    for payload in payloads:
        assert payload.pop("query") == canary
        assert canary not in json.dumps(payload)


def test_get_document_forbidden_equals_missing(server: MCPServer) -> None:
    e1, _, raw1 = call(server, "get_document", {"caller": "dave", "document_id": FALCON})
    e2, _, raw2 = call(server, "get_document", {"caller": "dave", "document_id": "nope"})
    assert e1 and e2 and raw1 == raw2 and "not found" in raw1
    assert "OC-CANARY" not in raw1
    ok, data, _ = call(server, "get_document", {"caller": "carol", "document_id": FALCON})
    assert not ok and data["passages"]


def test_unknown_caller_is_an_error(server: MCPServer) -> None:
    err, _, raw = call(server, "search", {"caller": "mallory", "query": "anything"})
    assert err and "unknown demo user" in raw


def test_feedback_and_audit_channel(server: MCPServer, settings: Settings) -> None:
    _, data, _ = call(server, "search", {"caller": "dave", "query": "guest wifi", "k": 1})
    chunk = data["hits"][0]["chunk_id"]
    err, receipt, _ = call(
        server, "submit_feedback", {"caller": "dave", "chunk_id": chunk, "rating": "up"}
    )
    assert not err and receipt["rating"] == 1
    _, doc, _ = call(server, "get_document", {"caller": "carol", "document_id": FALCON})
    err, _, raw = call(
        server,
        "submit_feedback",
        {"caller": "dave", "chunk_id": doc["passages"][0]["chunk_id"], "rating": "down"},
    )
    assert err and "not found" in raw
    with psycopg.connect(settings.database.url) as c:
        channels = {r[0] for r in c.execute("SELECT DISTINCT channel FROM audit_log")}
    assert channels == {"mcp"}


def test_invalid_arguments_rejected_before_api(server: MCPServer) -> None:
    err, _, _ = call(server, "search", {"caller": "alice", "query": "x", "k": 0})
    assert err
    err, _, _ = call(
        server, "submit_feedback", {"caller": "alice", "chunk_id": "c", "rating": "meh"}
    )
    assert err


def test_answer_tool(answer_server: MCPServer) -> None:
    err, data, _ = call(answer_server, "answer", {"caller": "carol", "question": "Project Falcon"})
    assert not err and data["status"] == "answered" and data["cited"] == [1]
    assert data["sources"][0]["citation"]["source_uri"].endswith("project_falcon.md")


@pytest.mark.parametrize("canary", FORBIDDEN_TO_DAVE)
def test_answer_tool_never_returns_forbidden_content(answer_server: MCPServer, canary: str) -> None:
    """The echo model repeats its prompt, so the question itself appears in `text`."""
    err, data, _ = call(answer_server, "answer", {"caller": "dave", "question": canary, "k": 20})
    assert not err
    assert canary not in json.dumps({k: v for k, v in data.items() if k not in ("query", "text")})
    assert canary not in (data["text"] or "").replace(f"Question: {canary}", "")


def test_answer_tool_unavailable_is_an_error(server: MCPServer) -> None:
    err, _, raw = call(server, "answer", {"caller": "alice", "question": "anything"})
    assert err and "answer unavailable" in raw and "not configured" in raw


def test_graph_tools_without_an_ontology_return_nothing(server: MCPServer) -> None:
    err, data, _ = call(server, "find_entities", {"caller": "carol", "query": "Kestrel"})
    assert not err and data["entities"] == [] and not data["hidden_count"]
    err, data, _ = call(server, "graph_schema", {"caller": "carol"})
    assert not err and data == {"types": [], "relations": []}
    err, _, msg = call(server, "get_entity", {"caller": "carol", "entity_id": "Product:KES-K2"})
    assert err and "not found" in msg

"""End-to-end smoke test for the Open Context MCP server.

Starts from a running API (127.0.0.1:8000) and a running MCP streamable-http
server (127.0.0.1:8001/mcp), then exercises tool discovery, permission-aware
search, hidden counts, documents and the knowledge graph.

Run with::

    uv run python scripts/mcp_smoke_test.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from mcp.client.streamable_http import streamable_http_client

from mcp import ClientSession

MCP_URL = "http://127.0.0.1:8001/mcp"

EXPECTED_TOOLS = {
    "search",
    "answer",
    "graph_schema",
    "find_entities",
    "get_entity",
    "get_document",
    "submit_feedback",
}

failures: list[str] = []


def check(condition: bool, message: str) -> None:
    if condition:
        print(f"PASS  {message}")
    else:
        print(f"FAIL  {message}")
        failures.append(message)


def payload(result: Any) -> dict[str, Any]:
    """Return the structured payload of a tool result."""
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    for item in result.content:
        text = getattr(item, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"no structured payload in {result!r}")


async def main() -> int:
    async with streamable_http_client(MCP_URL) as (read, write):  # noqa: SIM117
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            check(
                names >= EXPECTED_TOOLS,
                f"all tools listed: {sorted(EXPECTED_TOOLS - names)} missing",
            )

            # Alice may see the new Atlas release notes.
            atlas = payload(
                await session.call_tool(
                    "search",
                    {
                        "caller": "alice",
                        "query": "When does Atlas Fleet API 3.1 ship?",
                        "k": 3,
                    },
                )
            )
            hits = atlas["hits"]
            check(bool(hits), "alice gets new-document hits over MCP")
            check(
                hits[0]["citation"]["source_uri"].endswith(
                    "products/atlas_api_release_notes_2027_q1.pdf"
                ),
                "alice's top hit is the new Atlas PDF",
            )
            check(
                hits[0]["citation"]["location"]["page"] == 1,
                "citation carries the PDF page number",
            )
            check(
                hits[0]["freshness"]["is_stale"] is False,
                "freshly generated PDF is not stale",
            )

            # Dave may see the contractor guide but not the pricing PDF.
            contractor = payload(
                await session.call_tool(
                    "search",
                    {
                        "caller": "dave",
                        "query": "When are contractor timesheets due?",
                        "k": 3,
                    },
                )
            )
            check(
                contractor["hits"][0]["citation"]["source_uri"].endswith(
                    "products/field_service_contractor_guide.pdf"
                ),
                "dave's top hit is the contractor guide",
            )

            pricing = payload(
                await session.call_tool(
                    "search",
                    {
                        "caller": "dave",
                        "query": "What discount can account executives approve?",
                        "k": 5,
                    },
                )
            )
            leaked = json.dumps(pricing)
            check(pricing["hidden_count"] >= 1, "dave sees a hidden result count")
            check(
                "OC-CANARY-PRICING" not in leaked and "8 percent" not in leaked,
                "pricing content never reaches dave over MCP",
            )

            # The benefits document exists, but Dave may not fetch it.
            bob = payload(
                await session.call_tool(
                    "search",
                    {
                        "caller": "bob",
                        "query": "How much of the health insurance premium does the company pay?",
                        "k": 1,
                    },
                )
            )
            benefits_id = bob["hits"][0]["document_id"]
            denied = await session.call_tool(
                "get_document", {"caller": "dave", "document_id": benefits_id}
            )
            denied_is_error = getattr(denied, "is_error", getattr(denied, "isError", False))
            check(bool(denied_is_error), "dave cannot fetch the HR benefits PDF")

            allowed = payload(
                await session.call_tool(
                    "get_document", {"caller": "bob", "document_id": benefits_id}
                )
            )
            check(
                "16 weeks" not in json.dumps(allowed) and "80 percent" in json.dumps(allowed),
                "bob can fetch the HR benefits PDF",
            )

            # Graph tools still work after the re-ingest.
            schema = payload(await session.call_tool("graph_schema", {"caller": "carol"}))
            check(bool(schema.get("types")), "carol sees knowledge-graph entity types")

            found = payload(
                await session.call_tool(
                    "find_entities", {"caller": "carol", "query": "Polder", "k": 5}
                )
            )
            check(bool(found.get("entities")), "carol finds the Polder customer in the graph")

    print()
    if failures:
        print(f"MCP SMOKE TEST: FAIL ({len(failures)} check(s))")
        return 1
    print("MCP SMOKE TEST: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

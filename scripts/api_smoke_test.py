"""End-to-end smoke test for the Open Context HTTP API.

Assumes the API is running on 127.0.0.1:8000 and the extra PDFs from
``scripts/generate_test_pdfs.py`` have been ingested.

Run with::

    uv run python scripts/api_smoke_test.py
"""

from __future__ import annotations

import json
import sys
from typing import Any

import httpx

BASE = "http://127.0.0.1:8000"
PRICING = "file://company-docs/finance/pricing_and_discount_policy_2027.pdf"
ATLAS = "file://company-docs/products/atlas_api_release_notes_2027_q1.pdf"

failures: list[str] = []
warnings: list[str] = []


def check(condition: bool, message: str) -> None:
    if condition:
        print(f"PASS  {message}")
    else:
        print(f"FAIL  {message}")
        failures.append(message)


def warn(message: str) -> None:
    print(f"WARN  {message}")
    warnings.append(message)


def body(resp: httpx.Response) -> Any:
    return resp.json()


def main() -> int:
    client = httpx.Client(base_url=BASE, timeout=60.0)

    resp = client.get("/health")
    check(resp.status_code == 200 and body(resp)["status"] == "ok", "health endpoint is ok")

    resp = client.post("/v1/search", json={"query": "Atlas", "k": 3})
    check(resp.status_code == 401, "search without X-OC-User is rejected with 401")

    resp = client.post(
        "/v1/search",
        json={"query": "When does Atlas Fleet API 3.1 ship?", "k": 3},
        headers={"X-OC-User": "alice"},
    )
    search = body(resp)
    check(resp.status_code == 200, "alice search returns 200")
    check(bool(search["hits"]), "alice search returns hits")
    check(
        search["hits"][0]["citation"]["source_uri"] == ATLAS,
        "alice's top hit is the new Atlas PDF",
    )
    check(
        search["hits"][0]["citation"]["location"]["page"] == 1,
        "citation includes the PDF page",
    )
    check(search["hits"][0]["freshness"]["is_stale"] is False, "Atlas PDF is fresh")

    resp = client.post(
        "/v1/search",
        json={"query": "What discount can account executives approve?", "k": 5},
        headers={"X-OC-User": "carol"},
    )
    carol = body(resp)
    check(resp.status_code == 200, "carol search returns 200")
    check(
        carol["hits"][0]["citation"]["source_uri"] == PRICING,
        "carol's top hit is the new pricing PDF",
    )
    check("8 percent" in carol["hits"][0]["text"], "pricing answer is present")
    check(carol["hits"][0]["freshness"]["is_stale"] is True, "pricing PDF is flagged stale")
    pricing_document_id = carol["hits"][0]["document_id"]

    resp = client.post(
        "/v1/search",
        json={"query": "What discount can account executives approve?", "k": 5},
        headers={"X-OC-User": "dave"},
    )
    dave = body(resp)
    serialized = json.dumps(dave)
    check(resp.status_code == 200, "dave search returns 200")
    check(dave["hidden_count"] >= 1, "dave sees a hidden-result count")
    check("OC-CANARY-PRICING" not in serialized, "pricing canary never reaches dave")
    check(PRICING not in serialized, "pricing document never reaches dave")

    resp = client.get(f"/v1/documents/{pricing_document_id}", headers={"X-OC-User": "alice"})
    check(resp.status_code == 404, "alice gets 404 for the pricing document")

    resp = client.get(f"/v1/documents/{pricing_document_id}", headers={"X-OC-User": "carol"})
    document = body(resp)
    check(
        resp.status_code == 200 and document["source_uri"] == PRICING,
        "carol can fetch the pricing document",
    )
    check(
        any(p["citation"]["location"]["page"] == 2 for p in document["passages"]),
        "whole-document view keeps page citations",
    )

    resp = client.get("/v1/documents/does-not-exist", headers={"X-OC-User": "carol"})
    check(resp.status_code == 404, "unknown document id returns 404")

    resp = client.get("/v1/sources", headers={"X-OC-User": "bob"})
    sources = body(resp)
    company = next((s for s in sources if s["id"] == "company-docs"), None)
    check(resp.status_code == 200 and company is not None, "bob can list sources")
    check(
        company is not None and company["visible_documents"] >= 12,
        "bob's visible document count includes the new HR and all-staff PDFs",
    )

    resp = client.get("/v1/demo-users")
    users = body(resp)
    check(resp.status_code == 200 and len(users) == 4, "demo users endpoint returns 4 users")

    resp = client.get("/v1/audit", params={"limit": 50}, headers={"X-OC-User": "alice"})
    audit = body(resp)
    check(resp.status_code == 200 and bool(audit), "alice can read her audit log")
    check(
        any(
            e["channel"] == "api" and e["action"] == "search" and e["status"] == "ok" for e in audit
        ),
        "API searches are audited with channel=api",
    )

    resp = client.post(
        "/v1/feedback",
        json={
            "chunk_id": carol["hits"][0]["chunk_id"],
            "rating": "up",
            "comment": "new-data smoke test",
            "query": "What discount can account executives approve?",
        },
        headers={"X-OC-User": "carol"},
    )
    receipt = body(resp)
    check(
        resp.status_code in (200, 201) and receipt["rating"] == 1,
        "carol can submit feedback on a new-data hit",
    )

    resp = client.get("/v1/graph/schema", headers={"X-OC-User": "carol"})
    schema = body(resp)
    check(resp.status_code == 200 and bool(schema["types"]), "graph schema is available")

    resp = client.post(
        "/v1/entities/search",
        json={"query": "Polder", "k": 5},
        headers={"X-OC-User": "carol"},
    )
    found = body(resp)
    check(
        resp.status_code == 200 and any(e["type"] == "Customer" for e in found["entities"]),
        "carol finds the Polder customer in the graph",
    )

    resp = client.post(
        "/v1/entities/search",
        json={"query": "Polder", "k": 5},
        headers={"X-OC-User": "dave"},
    )
    dave_found = body(resp)
    check(
        resp.status_code == 200
        and not dave_found["entities"]
        and (dave_found["hidden_count"] or 0) >= 1,
        "dave sees a hidden count but no customer entities",
    )

    # Optional: the configured LLM is OpenAI in this environment. Treat a 503 as
    # a warning so the rest of the test still reports a result.
    resp = client.post(
        "/v1/answer",
        json={"query": "What discount can account executives approve?", "k": 4},
        headers={"X-OC-User": "carol"},
        timeout=180.0,
    )
    if resp.status_code == 200:
        answer = body(resp)
        check(answer["status"] in ("answered", "no_answer"), "answer request completes")
        check(
            any(s["citation"]["source_uri"] == PRICING for s in answer["sources"]),
            "answer sources include the new pricing PDF",
        )
        check(answer["uses_stale_sources"] is True, "answer flags its stale source")
        if answer["status"] == "answered":
            check(bool(answer["cited"]), "answered text cites its sources")
    elif resp.status_code == 503:
        warn("answer generation is unavailable (503); search paths are unaffected")
    else:
        check(False, f"answer request returned unexpected {resp.status_code}")

    client.close()
    print()
    if warnings:
        for message in warnings:
            print(f"WARNING: {message}")
    if failures:
        print(f"API SMOKE TEST: FAIL ({len(failures)} check(s))")
        return 1
    print("API SMOKE TEST: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""HTTP API: thin layer over ContextService (auth header, status codes, payloads)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from open_context.api.app import create_app
from open_context.core.config import Settings
from open_context.core.ingest.pipeline import document_id

pytestmark = pytest.mark.integration
FALCON = document_id("company-docs", "file://company-docs/exec/acquisition_plan_project_falcon.md")
CANARIES_FORBIDDEN_TO_DAVE = [
    "OC-CANARY-POSTMORTEM-ENG",
    "OC-CANARY-SALARY-BANDS",
    "OC-CANARY-HR-INVESTIGATIONS",
    "OC-CANARY-BUDGET-2027",
    "OC-CANARY-PROJECT-FALCON",
    "OC-CANARY-NO-ACL",
]


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as c:
        yield c


def as_user(user: str, client_name: str = "test") -> dict[str, str]:
    return {"X-OC-User": user, "X-OC-Client": client_name}


def test_identity_required(client: TestClient) -> None:
    assert client.post("/v1/search", json={"query": "x"}).status_code == 401
    r = client.post("/v1/search", json={"query": "x"}, headers=as_user("mallory"))
    assert r.status_code == 401 and r.json() == {"detail": "unknown demo user"}


def test_groups_cannot_be_injected_via_headers(client: TestClient) -> None:
    h = {**as_user("dave"), "X-OC-Groups": "executives", "X-OC-Principals": "group:executives"}
    r = client.post("/v1/search", json={"query": "OC-CANARY-PROJECT-FALCON", "k": 50}, headers=h)
    assert r.status_code == 200
    assert "OC-CANARY-PROJECT-FALCON" not in r.text.replace(
        '"query":"OC-CANARY-PROJECT-FALCON"', ""
    )
    assert client.get(f"/v1/documents/{FALCON}", headers=h).status_code == 404


def test_every_hit_has_source_freshness_and_citation(client: TestClient) -> None:
    r = client.post(
        "/v1/search", json={"query": "expense policy meals", "k": 10}, headers=as_user("alice")
    )
    body = r.json()
    assert r.status_code == 200 and body["hits"]
    assert isinstance(body["hidden_count"], int)
    for h in body["hits"]:
        assert h["citation"]["source_id"] == "company-docs"
        assert h["citation"]["source_uri"].startswith("file://company-docs/")
        assert h["citation"]["label"]
        assert h["freshness"]["source_modified_at"] and h["freshness"]["ingested_at"]
        assert isinstance(h["freshness"]["is_stale"], bool)


@pytest.mark.parametrize("canary", CANARIES_FORBIDDEN_TO_DAVE)
def test_raw_api_response_never_contains_forbidden_content(client: TestClient, canary: str) -> None:
    r = client.post(
        "/v1/search", json={"query": f"{canary} confidential", "k": 50}, headers=as_user("dave")
    )
    assert r.status_code == 200
    raw = r.text.replace(f'"query":"{canary} confidential"', "")
    assert canary not in raw


def test_document_forbidden_and_missing_are_identical(client: TestClient) -> None:
    forbidden = client.get(f"/v1/documents/{FALCON}", headers=as_user("dave"))
    missing = client.get("/v1/documents/does-not-exist", headers=as_user("dave"))
    assert forbidden.status_code == missing.status_code == 404
    assert forbidden.json() == missing.json()
    ok = client.get(f"/v1/documents/{FALCON}", headers=as_user("carol"))
    assert ok.status_code == 200 and ok.json()["passages"][0]["citation"]["label"]


def test_feedback(client: TestClient) -> None:
    hit = client.post(
        "/v1/search", json={"query": "guest wifi", "k": 1}, headers=as_user("dave")
    ).json()["hits"][0]
    r = client.post(
        "/v1/feedback",
        json={"chunk_id": hit["chunk_id"], "rating": "down", "comment": "outdated"},
        headers=as_user("dave"),
    )
    assert r.status_code == 201 and r.json()["rating"] == -1
    falcon = client.get(f"/v1/documents/{FALCON}", headers=as_user("carol")).json()
    r = client.post(
        "/v1/feedback",
        json={"chunk_id": falcon["passages"][0]["chunk_id"], "rating": "up"},
        headers=as_user("dave"),
    )
    assert r.status_code == 404
    r = client.post(
        "/v1/feedback", json={"chunk_id": hit["chunk_id"], "rating": "meh"}, headers=as_user("dave")
    )
    assert r.status_code == 422


@pytest.mark.parametrize(
    "body",
    [{"query": ""}, {"query": "x", "k": 0}, {"query": "x", "k": 51}, {"query": "x" * 1001}, {}],
)
def test_invalid_search_bodies(client: TestClient, body: dict[str, object]) -> None:
    assert client.post("/v1/search", json=body, headers=as_user("alice")).status_code == 422


def test_sources_and_audit(client: TestClient) -> None:
    client.post("/v1/search", json={"query": "budget"}, headers=as_user("carol", "ui"))
    src = client.get("/v1/sources", headers=as_user("dave")).json()
    assert src[0]["visible_documents"] == 4
    audit = client.get("/v1/audit?limit=5", headers=as_user("carol")).json()
    assert audit[0]["user_id"] == "carol" and audit[0]["channel"] == "ui"
    assert all(e["user_id"] == "carol" for e in audit)
    assert client.get("/v1/audit?limit=0", headers=as_user("carol")).status_code == 422


def test_demo_users_listed(client: TestClient) -> None:
    users = client.get("/v1/demo-users").json()
    assert {u["user_id"] for u in users} == {"admin", "alice", "bob", "carol", "dave"}


def test_ingest_status_is_off_by_default(client: TestClient) -> None:
    r = client.get("/v1/status/ingest")
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert r.json()["source_id"] is None and r.json()["started_at"] is None


def test_internal_errors_do_not_leak_details(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise RuntimeError("postgresql://user:hunter2@db/secret stack detail")

    with TestClient(create_app(settings), raise_server_exceptions=False) as c:
        monkeypatch.setattr(c.app.state.service, "search", boom)  # type: ignore[attr-defined]
        r = c.post("/v1/search", json={"query": "x"}, headers=as_user("alice"))
    assert r.status_code == 500
    assert r.json() == {"detail": "internal error"} and "hunter2" not in r.text


def test_unexpected_host_header_is_rejected(client: TestClient) -> None:
    """DNS-rebinding protection: only allowed Host headers reach the API."""
    r = client.get("/health", headers={"Host": "evil.example:8000"})
    assert r.status_code == 400
    assert client.get("/health", headers={"Host": "localhost:8000"}).status_code == 200


# -- answers -----------------------------------------------------------------------


def test_answer_endpoint(settings: Settings) -> None:
    from conftest import EchoLLM
    from open_context.core.service import ContextService

    svc = ContextService.from_settings(settings, llm=EchoLLM())
    with TestClient(create_app(settings, service_factory=lambda _: svc)) as c:
        assert c.post("/v1/answer", json={"query": "x"}).status_code == 401
        assert c.post("/v1/answer", json={"query": ""}, headers=as_user("alice")).status_code == 422
        r = c.post("/v1/answer", json={"query": "x", "k": 21}, headers=as_user("alice"))
        assert r.status_code == 422
        r = c.post("/v1/answer", json={"query": "guest wifi", "k": 2}, headers=as_user("dave"))
        body = r.json()
        assert r.status_code == 200 and body["status"] == "answered"
        assert len(body["sources"]) == 2 and body["model"] == "fake:echo"


def test_answer_disabled_returns_503(client: TestClient) -> None:
    r = client.post("/v1/answer", json={"query": "x"}, headers=as_user("alice"))
    assert r.status_code == 503
    assert r.json() == {"detail": "answer generation is not configured on this server"}

"""ContextService: auditing, validation, feedback, sources, audit visibility."""

from __future__ import annotations

import psycopg
import pytest

from open_context.core.config import Settings
from open_context.core.identity import UnknownUserError
from open_context.core.ingest.pipeline import document_id
from open_context.core.service import ContextService, InvalidRequestError, NotFoundError

pytestmark = pytest.mark.integration
FALCON = document_id("company-docs", "file://company-docs/exec/acquisition_plan_project_falcon.md")


def _audit_rows(settings: Settings) -> list[tuple[object, ...]]:
    with psycopg.connect(settings.database.url) as c:
        return c.execute(
            "SELECT user_id, action, channel, status, returned_ids, hidden_count, principals, "
            "query FROM audit_log ORDER BY id"
        ).fetchall()


def test_search_is_audited_with_returned_ids(service: ContextService, settings: Settings) -> None:
    res = service.search("dave", "office hours guest wifi", 5, channel="ui")
    (row,) = _audit_rows(settings)
    user, action, channel, status, returned, hidden, principals, query = row
    assert (user, action, channel, status) == ("dave", "search", "ui", "ok")
    assert returned == [h.chunk_id for h in res.hits] and len(returned) == len(res.hits) > 0
    assert hidden == res.hidden_count
    assert principals == ["user:dave", "group:contractors"]
    assert query == "office hours guest wifi"


def test_unknown_user_is_rejected_and_audited(service: ContextService, settings: Settings) -> None:
    with pytest.raises(UnknownUserError):
        service.search("mallory", "anything")
    assert _audit_rows(settings)[0][:4] == ("mallory", "search", "api", "unknown_user")


@pytest.mark.parametrize(
    ("query", "k"), [("", None), ("   ", None), ("x" * 1001, None), ("ok", 0), ("ok", 51)]
)
def test_invalid_search_is_rejected_and_audited(
    service: ContextService, settings: Settings, query: str, k: int | None
) -> None:
    with pytest.raises(InvalidRequestError):
        service.search("alice", query, k)
    assert _audit_rows(settings)[-1][3] == "invalid"


def test_forbidden_document_is_not_found_and_audited(
    service: ContextService, settings: Settings
) -> None:
    with pytest.raises(NotFoundError):
        service.get_document("dave", FALCON)
    row = _audit_rows(settings)[-1]
    assert row[1:4] == ("get_document", "api", "not_found") and row[4] == []
    view = service.get_document("carol", FALCON)
    assert _audit_rows(settings)[-1][4] == [p.chunk_id for p in view.passages]


def test_feedback_only_on_permitted_chunks(service: ContextService, settings: Settings) -> None:
    hit = service.search("dave", "guest wifi", 1).hits[0]
    receipt = service.submit_feedback("dave", hit.chunk_id, 1, " helpful ", "guest wifi")
    assert receipt.rating == 1
    falcon_chunk = service.get_document("carol", FALCON).passages[0].chunk_id
    with pytest.raises(NotFoundError):
        service.submit_feedback("dave", falcon_chunk, -1, "probe")
    with pytest.raises(NotFoundError):
        service.submit_feedback("dave", "no-such-chunk", 1)
    with pytest.raises(InvalidRequestError):
        service.submit_feedback("dave", hit.chunk_id, 5)
    with pytest.raises(InvalidRequestError):
        service.submit_feedback("dave", hit.chunk_id, 1, "x" * 2001)
    with psycopg.connect(settings.database.url) as c:
        rows = c.execute("SELECT user_id, chunk_id, rating, comment FROM feedback").fetchall()
    assert rows == [("dave", hit.chunk_id, 1, "helpful")]


def test_audit_view_shows_only_own_entries(service: ContextService) -> None:
    service.search("alice", "deployment")
    service.search("bob", "salary")
    service.search("alice", "architecture")
    entries = service.list_audit("alice", 10)
    assert {e.user_id for e in entries} == {"alice"}
    assert [e.query for e in entries if e.action == "search"] == ["architecture", "deployment"]


def test_sources_count_only_visible_documents(service: ContextService) -> None:
    expected = {"alice": (9, 2), "bob": (7, 1), "carol": (9, 1), "dave": (4, 1)}
    for user, (visible, stale) in expected.items():
        (src,) = service.list_sources(user)
        assert (src.visible_documents, src.stale_documents) == (visible, stale), user
        assert src.status == "has_stale_documents" and src.last_ingested_at is not None


def test_audit_failure_fails_closed(
    service: ContextService, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(**_: object) -> int:
        raise RuntimeError("audit store down")

    monkeypatch.setattr(service._audit, "record", broken)
    with pytest.raises(RuntimeError):
        service.search("alice", "deployment")


# -- answers -----------------------------------------------------------------------

from conftest import EchoLLM, ScriptedLLM  # noqa: E402
from open_context.core.llm import LLMError  # noqa: E402
from open_context.core.service import AnswerUnavailableError  # noqa: E402


def _answer_rows(settings: Settings) -> list[tuple[object, ...]]:
    with psycopg.connect(settings.database.url) as c:
        return c.execute(
            "SELECT status, target_id, returned_ids, hidden_count, query FROM audit_log "
            "WHERE action = 'answer' ORDER BY id"
        ).fetchall()


def test_answer_is_audited_with_passages_sent_to_model(
    answer_service: ContextService, settings: Settings, echo_llm: EchoLLM
) -> None:
    ans = answer_service.answer("alice", "hotel limit per night", channel="ui")
    assert ans.status == "answered" and ans.model == "fake:echo" and len(echo_llm.calls) == 1
    assert len(ans.sources) == settings.llm.max_passages  # default k for answers
    ((status, target, returned, hidden, query),) = _answer_rows(settings)
    assert (status, target, query) == ("ok", "fake:echo", "hotel limit per night")
    assert returned == [h.chunk_id for h in ans.sources] and hidden == ans.hidden_count
    with psycopg.connect(settings.database.url) as c:
        cols = {
            r[0]
            for r in c.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'audit_log'"
            )
        }
    assert not cols & {"prompt", "answer", "text"}  # the prompt and answer are never stored


def test_answer_disabled_is_reported_and_audited(
    service: ContextService, settings: Settings
) -> None:
    assert service.answers_enabled is False
    with pytest.raises(AnswerUnavailableError, match="not configured"):
        service.answer("alice", "anything")
    assert [r[0] for r in _answer_rows(settings)] == ["llm_disabled"]


def test_answer_llm_failure_is_safe_and_audited(settings: Settings) -> None:
    llm = ScriptedLLM(error=LLMError("the LLM server at http://127.0.0.1:11434 is not reachable"))
    svc = ContextService.from_settings(settings, llm=llm)
    try:
        with pytest.raises(AnswerUnavailableError, match="not reachable"):
            svc.answer("bob", "salary bands")
    finally:
        svc.close()
    ((status, _, returned, _, _),) = _answer_rows(settings)
    assert status == "llm_error" and returned  # what was sent before the failure is recorded


@pytest.mark.parametrize(
    ("reply", "status"),
    [("NOT_FOUND", "no_answer"), ("It is 42.", "uncited"), ("It is 42 [99].", "uncited")],
)
def test_answer_without_valid_citation_is_withheld(
    settings: Settings, reply: str, status: str
) -> None:
    svc = ContextService.from_settings(settings, llm=ScriptedLLM(reply))
    try:
        ans = svc.answer("dave", "guest wifi password")
    finally:
        svc.close()
    assert ans.status == status and ans.text is None and ans.cited == [] and ans.sources
    assert _answer_rows(settings)[0][0] == status


def test_answer_validation_and_unknown_user(answer_service: ContextService) -> None:
    with pytest.raises(InvalidRequestError):
        answer_service.answer("alice", "   ")
    with pytest.raises(InvalidRequestError):
        answer_service.answer("alice", "q", k=0)
    with pytest.raises(UnknownUserError):
        answer_service.answer("mallory", "q")


def test_stale_citation_is_flagged(answer_service: ContextService) -> None:
    ans = answer_service.answer("bob", "business meals reimbursed alcohol", k=1)
    assert ans.sources[0].citation.source_uri.endswith("expense_policy.md")
    assert ans.sources[0].freshness.is_stale and ans.uses_stale_sources

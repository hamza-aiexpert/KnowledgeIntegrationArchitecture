"""Gradio UI (thin client): view functions over the real API, plus the
acceptance test that the UI never *receives* hidden content, by recording
every HTTP response body the UI's client gets from the API.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from html import escape
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from open_context.api.app import create_app
from open_context.api_client import OpenContextClient
from open_context.core.config import Settings
from open_context.core.ingest.pipeline import document_id
from open_context.core.models import (
    Answer,
    Citation,
    EntityMention,
    EntityRelation,
    EntitySummary,
    EntityView,
    Freshness,
    GraphSource,
    Location,
    SearchHit,
)
from open_context.core.service import ContextService
from open_context.ui import views
from open_context.ui.app import build_ui

pytestmark = pytest.mark.integration

# doc -> users allowed (text-format sample docs that contain canaries)
CANARY_DOCS = {
    "OC-CANARY-POSTMORTEM-ENG": ("engineering/incident_postmortem_2026_09.md", {"alice", "carol"}),
    "OC-CANARY-SALARY-BANDS": ("hr/salary_bands_2026.md", {"bob", "carol"}),
    "OC-CANARY-HR-INVESTIGATIONS": ("hr/open_investigations.txt", {"bob"}),
    "OC-CANARY-BUDGET-2027": ("finance/budget_2027_draft.md", {"carol"}),
    "OC-CANARY-PROJECT-FALCON": ("exec/acquisition_plan_project_falcon.md", {"carol"}),
    "OC-CANARY-NO-ACL": ("legacy/unassigned_notes.md", set()),
}
USERS = ("alice", "bob", "carol", "dave")
PROBES = [
    *CANARY_DOCS,
    "salary bands engineer",
    "Project Falcon acquisition",
    "budget revenue headcount",
    "HR investigation",
    "confidential restricted",
]


class Recorder:
    """Collects every response body the UI's HTTP client receives."""

    def __init__(self) -> None:
        self.bodies: list[str] = []

    def __call__(self, response: httpx.Response) -> None:
        response.read()
        self.bodies.append(response.text)


@pytest.fixture
def ui(settings: Settings, service: ContextService) -> Iterator[tuple[OpenContextClient, Recorder]]:
    app = create_app(settings, service_factory=lambda _: service)
    with TestClient(app) as http:  # TestClient is an httpx.Client
        rec = Recorder()
        http.event_hooks["response"].append(rec)
        yield OpenContextClient(http, client_name="ui"), rec


def _strip_own_input(obj: Any) -> Any:
    """Drop `query` fields: they only echo what this same user typed."""
    if isinstance(obj, dict):
        return {k: _strip_own_input(v) for k, v in obj.items() if k != "query"}
    if isinstance(obj, list):
        return [_strip_own_input(v) for v in obj]
    return obj


def test_ui_never_receives_hidden_content(ui: tuple[OpenContextClient, Recorder]) -> None:
    client, rec = ui
    for user in USERS:
        rec.bodies.clear()
        rendered: list[str] = []
        for probe in PROBES:
            view = views.run_search(client, user, probe, 20)
            rendered += [
                views.render_hit(i, SearchHit.model_validate(h)) for i, h in enumerate(view.hits, 1)
            ]
            rendered.append(view.hidden)
        views.sources_rows(client, user)
        views.audit_rows(client, user, 200)
        assert len(rec.bodies) == len(PROBES) + 2
        received = json.dumps([_strip_own_input(json.loads(b)) for b in rec.bodies])
        for canary, (doc, allowed) in CANARY_DOCS.items():
            if user in allowed:
                continue
            doc_id = document_id("company-docs", f"file://company-docs/{doc}")
            for blob, where in ((received, "API responses"), ("".join(rendered), "rendered UI")):
                assert canary not in blob, f"{user}: {canary} in {where}"
                assert doc_id not in blob, f"{user}: id of {doc} in {where}"
                assert doc not in blob, f"{user}: path of {doc} in {where}"


def test_switching_identity_changes_results(ui: tuple[OpenContextClient, Recorder]) -> None:
    client, _ = ui
    q = "salary bands for engineers"
    uris = {
        u: {h["citation"]["source_uri"] for h in views.run_search(client, u, q, 5).hits}
        for u in USERS
    }
    salary = "file://company-docs/hr/salary_bands_2026.md"
    assert salary in uris["carol"] and salary in uris["bob"]
    assert salary not in uris["alice"] and salary not in uris["dave"]


def test_hidden_notice_is_count_only(ui: tuple[OpenContextClient, Recorder]) -> None:
    client, _ = ui
    view = views.run_search(client, "dave", "OC-CANARY-PROJECT-FALCON Project Falcon", 5)
    assert view.hidden.startswith("🔒 ") and view.hidden.endswith("hidden by access rules")
    assert "Falcon" not in view.hidden
    assert views.hidden_notice(0) == "" and views.hidden_notice(None) == ""
    assert views.hidden_notice(1) == "🔒 1 result hidden by access rules"


def test_stale_badge_and_citation_rendered(ui: tuple[OpenContextClient, Recorder]) -> None:
    client, _ = ui
    hits = [
        SearchHit.model_validate(h)
        for h in views.run_search(client, "bob", "business meals reimbursed alcohol", 5).hits
    ]
    expense = next(h for h in hits if h.citation.source_uri.endswith("expense_policy.md"))
    html = views.render_hit(1, expense)
    assert "STALE" in html and "Expense Policy" in html and "Source modified" in html
    fresh = views.run_search(client, "bob", "guest wifi reception", 1).hits[0]
    assert "fresh</span>" in views.render_hit(1, SearchHit.model_validate(fresh))


def test_render_escapes_document_html() -> None:
    now = datetime.now(UTC)
    hit = SearchHit(
        chunk_id='c"1',
        document_id="d",
        text="<script>alert(1)</script> & more",
        score=1.0,
        vector_rank=1,
        keyword_rank=None,
        citation=Citation(
            source_id="s",
            source_uri="file://s/<b>x</b>",
            document_id="d",
            document_title="<img src=x onerror=alert(1)>",
            location=Location(),
            label="<img src=x onerror=alert(1)>",
        ),
        freshness=Freshness(
            source_modified_at=now, ingested_at=now, age_days=0, stale_after_days=30, is_stale=False
        ),
    )
    html = views.render_hit(1, hit)
    assert "<script>" not in html and "<img" not in html and "<b>x" not in html
    assert "&lt;script&gt;" in html and 'data-chunk-id="c&quot;1"' in html


def test_feedback_sources_and_audit_views(ui: tuple[OpenContextClient, Recorder]) -> None:
    client, _ = ui
    hit = views.run_search(client, "dave", "guest wifi", 1).hits[0]
    assert "saved" in views.send_feedback(client, "dave", hit["chunk_id"], "up", "ok", "guest wifi")
    msg = views.send_feedback(client, "dave", "no-such-chunk", "down", None, None)
    assert msg.startswith("⚠️ Feedback not saved") and "not found" in msg
    rows, note = views.sources_rows(client, "dave")
    assert rows[0][2] == 4 and "only documents this identity may read" in note
    rows, _ = views.audit_rows(client, "dave")
    assert rows and all(r[2] == "ui" for r in rows)
    assert {r[1] for r in rows} >= {"search", "submit_feedback", "list_sources"}


def test_views_require_identity(ui: tuple[OpenContextClient, Recorder]) -> None:
    client, rec = ui
    assert views.run_search(client, None, "x", 5).status == "Select a demo identity first."
    assert views.sources_rows(client, None)[0] == []
    assert rec.bodies == []  # nothing was even requested


def test_build_ui_smoke(ui: tuple[OpenContextClient, Recorder]) -> None:
    client, _ = ui
    demo = build_ui(client)
    cfg = json.dumps(demo.config, default=str)
    assert "Demo identity, not real authentication" in cfg
    assert views.identity_choices(client)[0][1] == "alice"


def test_ui_analytics_off_by_default(
    ui: tuple[OpenContextClient, Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GRADIO_ANALYTICS_ENABLED", raising=False)
    assert build_ui(ui[0]).analytics_enabled is False


def test_served_app_disables_run_history_and_checks_host(
    ui: tuple[OpenContextClient, Recorder],
) -> None:
    from open_context.ui.app import build_app

    with TestClient(build_app(ui[0])) as web:
        assert web.get("/").status_code == 200
        assert web.get("/gradio_api/runs").status_code == 404  # run history off
        assert web.get("/", headers={"Host": "evil.example"}).status_code == 400
        assert web.get("/", headers={"Host": "localhost:7860"}).status_code == 200
        page = web.get("/").text
        assert "/gradio_api/runs" not in page


# -- answers -----------------------------------------------------------------------


@pytest.fixture
def answer_ui(
    settings: Settings, answer_service: ContextService
) -> Iterator[tuple[OpenContextClient, Recorder]]:
    app = create_app(settings, service_factory=lambda _: answer_service)
    with TestClient(app) as http:
        rec = Recorder()
        http.event_hooks["response"].append(rec)
        yield OpenContextClient(http, client_name="ui"), rec


def test_ui_answers_never_receive_hidden_content(
    answer_ui: tuple[OpenContextClient, Recorder],
) -> None:
    client, rec = answer_ui
    for user in USERS:
        rec.bodies.clear()
        rendered: list[str] = []
        for probe in PROBES:
            view = views.run_answer(client, user, probe, 20)
            assert view.answer_html and not view.status.startswith("⚠️"), view.status
            rendered.append(view.answer_html.replace(escape(probe), ""))
        received = json.dumps([_strip_own_input(json.loads(b)) for b in rec.bodies])
        for probe in PROBES:  # the echo model repeats the user's own question in `text`
            received = received.replace(probe, "")
        for canary, (doc, allowed) in CANARY_DOCS.items():
            if user in allowed:
                continue
            for blob, where in ((received, "API responses"), ("".join(rendered), "rendered UI")):
                assert canary not in blob, f"{user}: {canary} in {where}"
                assert doc not in blob, f"{user}: path of {doc} in {where}"


def test_answer_view_and_rendering(answer_ui: tuple[OpenContextClient, Recorder]) -> None:
    client, rec = answer_ui
    v = views.run_answer(client, "bob", "business meals reimbursed alcohol", 3)
    assert "Generated by <code>fake:echo</code>" in v.answer_html
    assert '<sup class="oc-ref">[1]</sup>' in v.answer_html
    assert "stale source" in v.answer_html and len(v.hits) == 3
    rec.bodies.clear()
    assert views.run_answer(client, None, "x", 5).status == "Select a demo identity first."
    assert views.run_answer(client, "bob", " ", 5).status == "Type a question."
    assert rec.bodies == []


def test_answer_disabled_message(ui: tuple[OpenContextClient, Recorder]) -> None:
    v = views.run_answer(ui[0], "alice", "anything", 5)
    assert v.status == "⚠️ answer generation is not configured on this server"
    assert v.answer_html == "" and v.hits == []


def test_render_answer_escapes_and_withholds() -> None:
    now = datetime.now(UTC)
    src = SearchHit(
        chunk_id="c",
        document_id="d",
        text="t",
        score=1.0,
        vector_rank=1,
        keyword_rank=None,
        citation=Citation(
            source_id="s",
            source_uri="u",
            document_id="d",
            document_title="T",
            location=Location(),
            label="<img src=x>",
        ),
        freshness=Freshness(
            source_modified_at=now, ingested_at=now, age_days=0, stale_after_days=30, is_stale=False
        ),
    )
    ans = Answer(
        query="q",
        status="answered",
        text="<script>x</script> yes [1]",
        cited=[1],
        sources=[src],
        model="m<b>",
    )
    html = views.render_answer(ans)
    assert "<script>" not in html and "<img" not in html and "m<b>" not in html
    assert '&lt;script&gt;x&lt;/script&gt; yes <sup class="oc-ref">[1]</sup>' in html
    withheld = views.render_answer(ans.model_copy(update={"status": "uncited", "text": None}))
    assert "cited no source" in withheld and "script" not in withheld


def test_render_entity_escapes_every_field() -> None:
    bad = "<script>x</script>"
    when = datetime(2026, 1, 1, tzinfo=UTC)
    fresh = Freshness(
        source_modified_at=when, ingested_at=when, age_days=0, stale_after_days=30, is_stale=False
    )
    src = GraphSource(
        document_id="d1", title=bad, source_id="s", source_uri="pg://x", freshness=fresh
    )
    loc = Location()
    view = EntityView(
        id="Customer:1",
        type="Customer",
        label=bad,
        aliases=[bad],
        properties={bad: bad},
        sources=[src],
        relations=[
            EntityRelation(
                predicate=bad,
                direction="out",
                entity=EntitySummary(id="Person:x", type="Person", label=bad),
                sources=[src],
            )
        ],
        mentions=[
            EntityMention(
                chunk_id="c1",
                excerpt=bad,
                citation=Citation(
                    source_id="s",
                    source_uri="pg://x",
                    document_id="d1",
                    document_title=bad,
                    location=loc,
                    label=bad,
                ),
            )
        ],
        hidden_relations=None,
        hidden_mentions=2,
    )
    out = views.render_entity(view)
    assert "<script>" not in out and escape(bad) in out
    assert "2 mentions hidden" in out and "relations hidden" not in out

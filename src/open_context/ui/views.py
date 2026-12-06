"""UI view functions: call the API, format what it returned. Nothing else.

There is deliberately no access, retrieval or staleness logic here: hits, the
hidden count, freshness and ``is_stale`` all come from the API. All text that
originates from documents is HTML-escaped before rendering.
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from typing import Any, Literal

from open_context.api_client import ApiError, OpenContextClient
from open_context.core.models import SearchHit

DEMO_BANNER = (
    "**Demo identity, not real authentication.** Pick a demo user to see what that "
    "user may see. Every request is sent to the API with this identity."
)
SNIPPET_CHARS = 600


def identity_choices(client: OpenContextClient) -> list[tuple[str, str]]:
    """(label, user_id) pairs for the identity selector."""
    return [
        (f"{u.display_name}: groups {', '.join(u.groups) or 'none'}", u.user_id)
        for u in client.demo_users()
    ]


def hidden_notice(hidden_count: int | None) -> str:
    """'N results hidden by access rules' (a count only, never details)."""
    if not hidden_count:
        return ""
    noun = "result" if hidden_count == 1 else "results"
    return f"🔒 {hidden_count} {noun} hidden by access rules"


def _snippet(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= SNIPPET_CHARS else text[: SNIPPET_CHARS - 1] + "…"


def render_hit(index: int, hit: SearchHit) -> str:
    """One result card as escaped HTML: snippet, citation, freshness, stale badge."""
    f = hit.freshness
    badge = (
        f'<span class="oc-badge oc-stale" title="Older than this source\'s '
        f'{f.stale_after_days}-day freshness threshold">STALE · {f.age_days} days old</span>'
        if f.is_stale
        else '<span class="oc-badge oc-fresh">fresh</span>'
    )
    return (
        f'<div class="oc-hit" data-chunk-id="{escape(hit.chunk_id)}">'
        f'<div class="oc-hit-head"><b>{index}.</b> {badge}</div>'
        f'<div class="oc-snippet">{escape(_snippet(hit.text))}</div>'
        f'<div class="oc-cite">📄 {escape(hit.citation.label)}'
        f" <code>{escape(hit.citation.source_uri)}</code></div>"
        f'<div class="oc-fresh">Source modified {f.source_modified_at:%Y-%m-%d %H:%M} UTC'
        f" · ingested {f.ingested_at:%Y-%m-%d %H:%M} UTC</div>"
        "</div>"
    )


@dataclass
class SearchView:
    """What the Search tab shows after a query."""

    status: str
    hidden: str
    hits: list[dict[str, Any]]
    """Permitted hits as JSON-able dicts (kept in UI state for feedback buttons)."""


def run_search(client: OpenContextClient, user: str | None, query: str, k: int) -> SearchView:
    """Search as ``user``; errors become a status message."""
    if not user:
        return SearchView("Select a demo identity first.", "", [])
    if not query.strip():
        return SearchView("Type a question or keywords.", "", [])
    try:
        res = client.search(user, query, k)
    except ApiError as e:
        return SearchView(f"⚠️ {e}", "", [])
    status = f"{len(res.hits)} result(s) for user `{escape(user)}`"
    return SearchView(
        status, hidden_notice(res.hidden_count), [h.model_dump(mode="json") for h in res.hits]
    )


def send_feedback(
    client: OpenContextClient,
    user: str | None,
    chunk_id: str,
    rating: Literal["up", "down"],
    comment: str | None,
    query: str | None,
) -> str:
    """Submit feedback for one result; returns a status message."""
    if not user:
        return "Select a demo identity first."
    try:
        client.submit_feedback(user, chunk_id, rating, (comment or "").strip() or None, query)
    except ApiError as e:
        return f"⚠️ Feedback not saved: {e}"
    return "👍 Thanks, feedback saved." if rating == "up" else "👎 Thanks, feedback saved."


SOURCE_HEADERS = [
    "Source",
    "Kind",
    "Documents you can see",
    "Stale",
    "Last ingested (UTC)",
    "Freshness",
    "Threshold (days)",
]


def sources_rows(client: OpenContextClient, user: str | None) -> tuple[list[list[Any]], str]:
    """Rows for the Sources table and a status line."""
    if not user:
        return [], "Select a demo identity first."
    try:
        sources = client.sources(user)
    except ApiError as e:
        return [], f"⚠️ {e}"
    labels = {
        "fresh": "✅ fresh",
        "has_stale_documents": "⚠️ has stale documents",
        "never_ingested": "⛔ never ingested",
    }
    rows = [
        [
            s.id,
            s.kind,
            s.visible_documents,
            s.stale_documents,
            f"{s.last_ingested_at:%Y-%m-%d %H:%M}" if s.last_ingested_at else "never",
            labels.get(s.status, s.status),
            s.stale_after_days,
        ]
        for s in sources
    ]
    return rows, "Counts include only documents this identity may read."


AUDIT_HEADERS = ["When (UTC)", "Action", "Client", "Query / target", "Returned", "Hidden", "Status"]


def audit_rows(
    client: OpenContextClient, user: str | None, limit: int = 50
) -> tuple[list[list[Any]], str]:
    """Rows for the Audit table (the selected identity's own entries)."""
    if not user:
        return [], "Select a demo identity first."
    try:
        entries = client.audit(user, limit)
    except ApiError as e:
        return [], f"⚠️ {e}"
    rows = [
        [
            f"{e.at:%Y-%m-%d %H:%M:%S}",
            e.action,
            e.channel,
            e.query or e.target_id or "",
            len(e.returned_ids),
            "" if e.hidden_count is None else e.hidden_count,
            e.status,
        ]
        for e in entries
    ]
    return rows, f"Showing the {len(rows)} most recent entries for `{escape(user)}` only."

"""UI view functions: call the API, format what it returned. Nothing else.

There is deliberately no access, retrieval or staleness logic here: hits, the
hidden count, freshness and ``is_stale`` all come from the API. All text that
originates from documents is HTML-escaped before rendering.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from typing import Any, Literal

from open_context.api_client import ApiError, OpenContextClient
from open_context.core.models import (
    Answer,
    EntityView,
    GraphRelationInfo,
    GraphSchema,
    GraphSource,
    SearchHit,
)

DEMO_BANNER = (
    "**Demo identity, not real authentication.** Pick a demo user to see what that "
    "user may see. Every request is sent to the API with this identity."
)
SNIPPET_CHARS = 600


def identity_choices(client: OpenContextClient) -> list[tuple[str, str]]:
    """(label, user_id) pairs for the identity selector.

    Admin-only identities are listed last so the UI starts as an ordinary reader
    (display order only: the API decides who is an admin).
    """
    users = sorted(client.demo_users(), key=lambda u: list(u.groups) == ["admins"])
    return [(f"{u.display_name}: groups {', '.join(u.groups) or 'none'}", u.user_id) for u in users]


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


def run_search(
    client: OpenContextClient, user: str | None, query: str | None, k: int
) -> SearchView:
    """Search as ``user``; errors become a status message."""
    query = query or ""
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


_REF_RE = re.compile(r"\[(\d{1,3})\]")

ANSWER_MESSAGES = {
    "no_answer": "The passages you may read do not answer this question.",
    "uncited": "The model's reply cited no source, so it is not shown. "
    "The passages it read are listed below.",
    "no_sources": "Nothing you may read matches this question, so no answer was generated.",
}


def render_answer(answer: Answer) -> str:
    """The answer card as escaped HTML. ``[n]`` refers to result ``n`` below."""
    model = escape(answer.model)
    if answer.status != "answered" or not answer.text:
        msg = ANSWER_MESSAGES.get(answer.status, "No answer.")
        return f'<div class="oc-answer"><b>Answer</b><p>{escape(msg)}</p></div>'
    body = _REF_RE.sub(r'<sup class="oc-ref">[\1]</sup>', escape(answer.text))
    cited = []
    for n in answer.cited:
        hit = answer.sources[n - 1]
        stale = " · STALE" if hit.freshness.is_stale else ""
        cited.append(f"<li>[{n}] {escape(hit.citation.label)}{stale}</li>")
    stale_note = (
        '<p class="oc-answer-warn">⚠️ The answer uses a stale source; it may be out of date.</p>'
        if answer.uses_stale_sources
        else ""
    )
    return (
        '<div class="oc-answer">'
        f"<b>Answer</b>"
        f'<div class="oc-answer-text">{body}</div>'
        f"{stale_note}"
        f'<ul class="oc-answer-cites">{"".join(cited)}</ul>'
        f'<div class="oc-answer-meta">Generated by <code>{model}</code> from '
        f"{len(answer.sources)} passage(s) you may read, shown below. Check the citations.</div>"
        "</div>"
    )


@dataclass
class AnswerView:
    """What the Search tab shows after an answer request."""

    answer_html: str
    status: str
    hidden: str
    hits: list[dict[str, Any]]


def run_answer(
    client: OpenContextClient, user: str | None, query: str | None, k: int
) -> AnswerView:
    """Ask the API for an answer as ``user``; the sources become the result list."""
    query = query or ""
    if not user:
        return AnswerView("", "Select a demo identity first.", "", [])
    if not query.strip():
        return AnswerView("", "Type a question.", "", [])
    try:
        ans = client.answer(user, query, min(k, 20))
    except ApiError as e:
        return AnswerView("", f"⚠️ {e}", "", [])
    status = f"Answer for user `{escape(user)}` from {len(ans.sources)} passage(s)"
    return AnswerView(
        render_answer(ans),
        status,
        hidden_notice(ans.hidden_count),
        [h.model_dump(mode="json") for h in ans.sources],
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


# -- knowledge graph ----------------------------------------------------------------


@dataclass
class EntitySearchView:
    """What the Knowledge graph tab shows after a search."""

    status: str
    hidden: str
    choices: list[tuple[str, str]]
    """(label, entity id) pairs for the entity selector."""


def _entity_choice(type_name: str, label: str, entity_id: str) -> tuple[str, str]:
    return (f"{label} ({type_name})", entity_id)


def run_entity_search(
    client: OpenContextClient, user: str | None, query: str | None
) -> EntitySearchView:
    """Find entities as ``user``; errors become a status message."""
    query = query or ""
    if not user:
        return EntitySearchView("Select a demo identity first.", "", [])
    if not query.strip():
        return EntitySearchView("Type part of a name, e.g. Kestrel or Polder.", "", [])
    try:
        res = client.find_entities(user, query, k=50)
    except ApiError as e:
        return EntitySearchView(f"⚠️ {e}", "", [])
    choices = [_entity_choice(e.type, e.label, e.id) for e in res.entities]
    status = (
        f"{len(choices)} entit{'y' if len(choices) == 1 else 'ies'} for user `{escape(user)}`"
        + (": pick one below." if choices else ".")
    )
    hidden = ""
    if res.hidden_count:
        noun = "entity" if res.hidden_count == 1 else "entities"
        hidden = f"🔒 {res.hidden_count} {noun} hidden by access rules"
    return EntitySearchView(status, hidden, choices)


def _source_line(src: GraphSource) -> str:
    f = src.freshness
    badge = (
        f' <span class="oc-badge oc-stale">STALE · {f.age_days} days old</span>'
        if f.is_stale
        else ""
    )
    return (
        f"<li>📄 {escape(src.title)} <code>{escape(src.source_uri)}</code>"
        f" · modified {f.source_modified_at:%Y-%m-%d}{badge}</li>"
    )


def render_entity(view: EntityView) -> str:
    """One entity as escaped HTML: properties, sources, relations, mentions."""
    props = "".join(
        f"<tr><td>{escape(k)}</td><td>{escape(str(v))}</td></tr>"
        for k, v in sorted(view.properties.items())
    )
    aliases = f" · also known as {escape(', '.join(view.aliases))}" if view.aliases else ""
    rels = "".join(
        f"<li>{'→' if r.direction == 'out' else '←'} <b>{escape(r.predicate)}</b>: "
        f"{escape(r.entity.label)} ({escape(r.entity.type)}) <code>{escape(r.entity.id)}</code>"
        f" <span class='oc-fresh'>from {escape(', '.join(s.title for s in r.sources))}</span></li>"
        for r in view.relations
    )
    ments = "".join(
        f"<li><div class='oc-snippet'>{escape(m.excerpt)}</div>"
        f"<div class='oc-cite'>📄 {escape(m.citation.label)}</div></li>"
        for m in view.mentions
    )

    def hidden(n: int | None, noun: str) -> str:
        return f"<p>🔒 {n} {noun}{'' if n == 1 else 's'} hidden by access rules</p>" if n else ""

    return (
        f'<div class="oc-entity"><h3>{escape(view.label)}</h3>'
        f"<div class='oc-fresh'>{escape(view.type)} · <code>{escape(view.id)}</code>{aliases}</div>"
        + (f"<table class='oc-props'>{props}</table>" if props else "")
        + "<h4>Built from</h4><ul>"
        + "".join(_source_line(src) for src in view.sources)
        + "</ul><h4>Relations</h4>"
        + (f"<ul>{rels}</ul>" if rels else "<p>None visible.</p>")
        + hidden(view.hidden_relations, "relation")
        + "<h4>Mentioned in</h4>"
        + (f"<ul>{ments}</ul>" if ments else "<p>No visible passage mentions it.</p>")
        + hidden(view.hidden_mentions, "mention")
        + "</div>"
    )


def run_entity(
    client: OpenContextClient, user: str | None, entity_id: str | None
) -> tuple[str, list[tuple[str, str]]]:
    """(entity HTML, related entities as selector choices) for ``user``."""
    if not user or not entity_id:
        return "", []
    try:
        view = client.get_entity(user, entity_id)
    except ApiError as e:
        return f"<p>⚠️ {escape(str(e))}</p>", []
    related = [_entity_choice(r.entity.type, r.entity.label, r.entity.id) for r in view.relations]
    return render_entity(view), related


# -- ontology graph ----------------------------------------------------------------

_ONTOLOGY_W = 920
_NODE_W = 156
_NODE_H = 64


@dataclass
class OntologyView:
    """The visible ontology as a status line and an SVG diagram."""

    status: str
    html: str


def _empty_ontology_html() -> str:
    return (
        '<div class="oc-ontology"><p class="oc-muted">'
        "No entity types are visible to this identity. Ingest data and build the graph "
        "(<code>oc ingest</code>), or choose an identity that may read a source document."
        "</p></div>"
    )


def _edge_points(
    a: tuple[float, float], b: tuple[float, float]
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Trim a center-to-center line to just outside each node rectangle."""
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    dist = math.hypot(dx, dy) or 1.0
    ux, uy = dx / dist, dy / dist
    half_w, half_h = _NODE_W / 2 + 6, _NODE_H / 2 + 6
    t = min(half_w / abs(ux) if ux else math.inf, half_h / abs(uy) if uy else math.inf)
    return (ax + ux * t, ay + uy * t), (bx - ux * t, by - uy * t)


def _relation_label(rel: GraphRelationInfo) -> str:
    return f"{rel.name} (one)" if rel.cardinality == "one" else rel.name


def render_ontology_svg(schema: GraphSchema) -> str:
    """The visible ontology as a deterministic SVG: nodes are types, arrows are relations.

    Self-contained markup (no external script or stylesheet), so it works offline.
    All names and descriptions are escaped.
    """
    types = sorted(schema.types, key=lambda t: t.name)
    if not types:
        return _empty_ontology_html()

    n = len(types)
    radius = max(150.0, min(330.0, 70.0 + 34.0 * n))
    names = {t.name for t in types}
    has_loop = any(r.domain == r.range and r.domain in names for r in schema.relations)
    height = int(2 * radius + (230 if has_loop else 150))
    cx, cy = _ONTOLOGY_W / 2, height / 2
    pos: dict[str, tuple[float, float]] = {}
    for i, t in enumerate(types):
        if n == 1:
            pos[t.name] = (cx, cy)
            continue
        angle = -math.pi / 2 + 2 * math.pi * i / n
        pos[t.name] = (cx + radius * math.cos(angle), cy + radius * math.sin(angle))

    drawn = [
        r
        for r in sorted(schema.relations, key=lambda r: r.name)
        if r.domain in pos and r.range in pos
    ]
    groups: dict[tuple[str, str], list[GraphRelationInfo]] = {}
    for rel in drawn:
        groups.setdefault((rel.domain, rel.range), []).append(rel)

    edges: list[str] = []
    labels: list[str] = []
    for (domain, rng), rels in groups.items():
        for idx, rel in enumerate(rels):
            offset = (idx - (len(rels) - 1) / 2) * 14
            title = escape(
                f"{rel.description or rel.name}\n{rel.domain} -> {rel.range} "
                f"(cardinality: {rel.cardinality})"
            )
            if domain == rng:
                x, y = pos[domain]
                loop = 46 + abs(offset) * 2
                path = (
                    f"M {x - 28:.1f} {y - _NODE_H / 2:.1f} "
                    f"C {x - 72:.1f} {y - _NODE_H / 2 - loop:.1f}, "
                    f"{x + 72:.1f} {y - _NODE_H / 2 - loop:.1f}, "
                    f"{x + 28:.1f} {y - _NODE_H / 2:.1f}"
                )
                edges.append(
                    f'<path d="{path}" fill="none" stroke="#7b89a3" stroke-width="1.6" '
                    f'stroke-dasharray="5 4" marker-end="url(#oc-onto-arrow)">'
                    f"<title>{title}</title></path>"
                )
                labels.append(
                    f'<text x="{x:.1f}" y="{y - _NODE_H / 2 - loop + 14:.1f}" '
                    f'text-anchor="middle" font-size="11.5" fill="#44506a" '
                    f'paint-order="stroke" stroke="#ffffff" stroke-width="4">'
                    f"{escape(_relation_label(rel))}</text>"
                )
                continue
            start, end = _edge_points(pos[domain], pos[rng])
            dx, dy = end[0] - start[0], end[1] - start[1]
            length = math.hypot(dx, dy) or 1.0
            px, py = -dy / length, dx / length
            sx, sy = start[0] + px * offset, start[1] + py * offset
            ex, ey = end[0] + px * offset, end[1] + py * offset
            # Near the source end, not the midpoint: opposite-direction and long
            # chords then label in different places instead of on top of each other.
            lx = sx + (ex - sx) * 0.32 + px * 11
            ly = sy + (ey - sy) * 0.32 + py * 11
            edges.append(
                f'<line x1="{sx:.1f}" y1="{sy:.1f}" x2="{ex:.1f}" y2="{ey:.1f}" '
                f'stroke="#7b89a3" stroke-width="1.6" marker-end="url(#oc-onto-arrow)">'
                f"<title>{title}</title></line>"
            )
            labels.append(
                f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="middle" font-size="11.5" '
                f'fill="#44506a" paint-order="stroke" stroke="#ffffff" stroke-width="4">'
                f"{escape(_relation_label(rel))}</text>"
            )

    nodes: list[str] = []
    for t in types:
        x, y = pos[t.name]
        noun = "entity" if t.visible_entities == 1 else "entities"
        props = f"{len(t.properties)} prop{'' if len(t.properties) == 1 else 's'}"
        title = escape(
            f"{t.description or t.name}\n{props}: {', '.join(t.properties) or 'none'}\n"
            f"{t.visible_entities} visible {noun}"
        )
        nodes.append(
            f"<g><title>{title}</title>"
            f'<rect x="{x - _NODE_W / 2:.1f}" y="{y - _NODE_H / 2:.1f}" width="{_NODE_W}" '
            f'height="{_NODE_H}" rx="10" fill="#f7f9fc" stroke="#5b6b8c" stroke-width="1.4"/>'
            f'<text x="{x:.1f}" y="{y - 7:.1f}" text-anchor="middle" font-size="14" '
            f'font-weight="600" fill="#1d2b45">{escape(t.name)}</text>'
            f'<text x="{x:.1f}" y="{y + 13:.1f}" text-anchor="middle" font-size="11" '
            f'fill="#5a6a85">{t.visible_entities} {noun} · {props}</text>'
            "</g>"
        )

    return (
        '<div class="oc-ontology">'
        f'<svg viewBox="0 0 {_ONTOLOGY_W} {height}" width="100%" '
        f'style="max-width:{_ONTOLOGY_W}px;height:auto" role="img" aria-label="Ontology graph">'
        '<defs><marker id="oc-onto-arrow" viewBox="0 0 10 10" refX="9" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M 0 0 L 10 5 L 0 10 z" fill="#7b89a3"/></marker></defs>'
        + "".join(edges)
        + "".join(nodes)
        + "".join(labels)
        + "</svg></div>"
    )


def run_ontology_schema(client: OpenContextClient, user: str | None) -> OntologyView:
    """The ontology types and relations ``user`` can see, drawn as an SVG."""
    if not user:
        return OntologyView("Select a demo identity first.", "")
    try:
        schema = client.graph_schema(user)
    except ApiError as e:
        return OntologyView(f"⚠️ {e}", "")
    if not schema.types:
        return OntologyView(
            "No entity types are visible to this identity yet.", _empty_ontology_html()
        )
    status = (
        f"{len(schema.types)} type(s) and {len(schema.relations)} relation(s) visible to "
        f"`{escape(user)}`. Every type shown has at least one entity you may read."
    )
    return OntologyView(status, render_ontology_svg(schema))


# -- ontology proposal (operator action) -------------------------------------------

ProposeFn = Callable[..., Any]


@dataclass
class ProposalView:
    """Result of one proposal pass, formatted for the UI."""

    status: str
    html: str


def run_proposal(propose: ProposeFn | None, *, force: bool = True) -> ProposalView:
    """Run the injected proposer and format the candidate summary.

    This is an operator action (like ``oc ontology propose``), not a caller
    request: the funnels in ``ui/app.py`` build the local-only LLM client. It
    never applies the candidate to the configured ontology.
    """
    if propose is None:
        return ProposalView("Proposal is not configured for this UI process.", "")
    try:
        result = propose(force=force)
    except ValueError as e:  # OntologyProposalError / OntologyDraftError
        return ProposalView(f"⚠️ {e}", "")
    except Exception as e:  # a silent failure leaves the button looking dead
        return ProposalView(f"⚠️ Proposal failed: {type(e).__name__}: {e}", "")

    if not result.types_added and not result.relations_added:
        notes = "".join(f"<li>{escape(n)}</li>" for n in result.notes)
        return ProposalView(
            "No additions proposed.",
            '<div class="oc-proposal"><p><b>No additions proposed.</b> '
            f"{_chunk_phrase(result.chunks_sent)} were considered; nothing was written.</p>"
            + (f"<ul>{notes}</ul>" if notes else "")
            + "</div>",
        )

    added: list[str] = []
    if result.types_added:
        added.append(
            "New types: " + ", ".join(f"<code>{escape(n)}</code>" for n in result.types_added)
        )
    if result.relations_added:
        added.append(
            "New relations: "
            + ", ".join(f"<code>{escape(n)}</code>" for n in result.relations_added)
        )
    written = (
        f"<p>Candidate written to <code>{escape(str(result.written))}</code> — validated, "
        "<b>not applied</b>. Review it, then merge it into <code>ontology.yaml</code> "
        "(or point <code>graph.ontology</code> at it) and rebuild the graph.</p>"
        if result.written is not None
        else "<p>The candidate could not be written.</p>"
    )
    notes = "".join(f"<li>{escape(n)}</li>" for n in result.notes)
    html = (
        '<div class="oc-proposal">'
        f"<p><b>{len(result.types_added)} type(s), {len(result.relations_added)} relation(s)</b> "
        f"from {_chunk_phrase(result.chunks_sent)} · model "
        f"<code>{escape(result.llm_model or 'unknown')}</code></p>"
        + "".join(f"<p>{line}</p>" for line in added)
        + written
        + (f"<ul>{notes}</ul>" if notes else "")
        + "</div>"
    )
    status = (
        f"Proposal done: {len(result.types_added)} type(s), "
        f"{len(result.relations_added)} relation(s)."
    )
    return ProposalView(status, html)


def _chunk_phrase(chunks: int) -> str:
    return f"{chunks} new chunk{'s' if chunks != 1 else ''}"

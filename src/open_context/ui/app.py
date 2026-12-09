"""Gradio Blocks UI: a thin client over the Open Context API.

Layout and event wiring only; everything shown comes from ``views`` (which only
calls the API). Run with ``oc ui --api-url http://127.0.0.1:8000``.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import gradio as gr
import httpx
from fastapi import FastAPI
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from open_context.api_client import OpenContextClient
from open_context.core.models import SearchHit
from open_context.net import trusted_host_list
from open_context.ui import views
from open_context.ui.admin_tabs import build_admin_tabs

if TYPE_CHECKING:
    from collections.abc import Callable

    from open_context.core.config import Settings
    from open_context.core.ontology_propose import ProposalResult

CSS = """
.oc-hit { border: 1px solid var(--border-color-primary); border-radius: 8px;
          padding: 10px 12px; margin: 2px 0; }
.oc-hit-head { display: flex; gap: 8px; align-items: center; margin-bottom: 4px; }
.oc-snippet { white-space: pre-wrap; margin: 4px 0 6px; }
.oc-cite { font-size: 0.92em; }
.oc-cite code { font-size: 0.85em; opacity: 0.75; }
.oc-fresh { font-size: 0.85em; opacity: 0.8; margin-top: 2px; }
.oc-badge { font-size: 0.75em; font-weight: 600; padding: 1px 8px; border-radius: 10px; }
.oc-stale { background: #fde2c8; color: #8a3b00; }
.oc-fresh { }
.oc-badge.oc-fresh { background: #d7f2dd; color: #145a24; }
.oc-banner { border-left: 4px solid #d98b00; padding-left: 10px; }
.oc-answer { border: 1px solid var(--border-color-primary); border-left: 4px solid #3b6fd9;
             border-radius: 8px; padding: 10px 12px; }
.oc-answer-text { white-space: pre-wrap; margin: 6px 0; }
.oc-answer-warn { color: #8a3b00; }
.oc-answer-cites { font-size: 0.92em; margin: 4px 0; }
.oc-answer-meta { font-size: 0.85em; opacity: 0.8; }
.oc-entity h4 { margin: 12px 0 4px; }
.oc-props td { padding: 2px 12px 2px 0; }
.oc-muted { opacity: 0.75; }
.oc-ontology { overflow-x: auto; max-width: 100%; }
.oc-proposal { border: 1px solid var(--border-color-primary); border-left: 4px solid #3b6fd9;
               border-radius: 8px; padding: 10px 12px; }
.oc-proposal ul { margin: 6px 0; }
"""


def build_ui(client: OpenContextClient, propose: views.ProposeFn | None = None) -> gr.Blocks:
    """Build the Blocks app around an API client."""
    demo: gr.Blocks
    # Telemetry off unless the operator explicitly opts in.
    analytics = os.environ.get("GRADIO_ANALYTICS_ENABLED") == "True"
    with gr.Blocks(title="Open Context", analytics_enabled=analytics) as demo:
        gr.Markdown("# Open Context\nPermission-aware company knowledge, with sources.")
        with gr.Row():
            identity = gr.Dropdown(label="Demo identity", choices=[], value=None, scale=2)
            gr.Markdown(views.DEMO_BANNER, elem_classes=["oc-banner"])

        hits_state = gr.State([])
        last_query = gr.State("")

        with gr.Tab("Search"):
            with gr.Row():
                query = gr.Textbox(
                    label="Ask or search",
                    placeholder="e.g. hotel limit per night",
                    scale=5,
                    autofocus=True,
                )
                k = gr.Slider(1, 20, value=5, step=1, label="Results", scale=1)
            with gr.Row():
                search_btn = gr.Button("Search", variant="primary")
                answer_btn = gr.Button("Answer with LLM")
            answer_html = gr.HTML()
            status = gr.Markdown()
            hidden = gr.Markdown()

            @gr.render(inputs=[hits_state, identity, last_query])  # type: ignore[untyped-decorator]
            def _results(hits: list[dict[str, Any]], user: str | None, q: str) -> None:
                for i, raw in enumerate(hits, 1):
                    hit = SearchHit.model_validate(raw)
                    with gr.Group():
                        gr.HTML(views.render_hit(i, hit))
                        with gr.Row():
                            comment = gr.Textbox(
                                placeholder="Optional comment",
                                show_label=False,
                                scale=6,
                                max_lines=2,
                            )
                            up = gr.Button("👍", scale=0, min_width=60)
                            down = gr.Button("👎", scale=0, min_width=60)
                        note = gr.Markdown()

                    def _vote(c: str, rating: str, chunk_id: str = hit.chunk_id) -> str:
                        return views.send_feedback(client, user, chunk_id, rating, c, q)  # type: ignore[arg-type]

                    up.click(lambda c, _v=_vote: _v(c, "up"), inputs=[comment], outputs=[note])
                    down.click(lambda c, _v=_vote: _v(c, "down"), inputs=[comment], outputs=[note])

        with gr.Tab("Knowledge graph") as graph_tab:
            gr.Markdown(
                "Entities and relations built from the ontology. You see an entity only if "
                "you may read every source it was built from."
            )
            with gr.Row():
                onto_btn = gr.Button("Show ontology graph", scale=1)
            onto_status = gr.Markdown()
            onto_html = gr.HTML()
            gr.Markdown(
                "**Ontology.** Nodes are entity types you can see at least one entity of; "
                "arrows point from the subject (domain) to the object (range). Hover a node "
                "for its properties and count.\n\n"
                "**Propose from new data (operator).** Asks the local Ollama model for new "
                "types and relations in chunks added since the last proposal. It writes a "
                "candidate file and never applies it; a proposed type builds no entities "
                "until a source table maps to it. May take a few minutes on CPU."
            )
            propose_btn = gr.Button(
                "Propose ontology from new data",
                variant="primary",
                interactive=propose is not None,
            )
            if propose is None:
                gr.Markdown(
                    "_Proposal is not configured for this UI process; run `oc ui` with the "
                    "same config and environment as the API._"
                )
            propose_html = gr.HTML()
            gr.Markdown("---\n### Entities")
            with gr.Row():
                graph_query = gr.Textbox(
                    label="Find an entity", placeholder="e.g. Kestrel, Polder, C-2026", scale=5
                )
                graph_btn = gr.Button("Find", variant="primary", scale=1)
            graph_status = gr.Markdown()
            graph_hidden = gr.Markdown()
            entity_dd = gr.Dropdown(
                label="Entity (related entities are added after you open one)",
                choices=[],
                value=None,
            )
            entity_html = gr.HTML()
            entity_choices = gr.State([])

        with gr.Tab("Sources") as sources_tab:
            sources_status = gr.Markdown()
            sources_tbl = gr.Dataframe(headers=views.SOURCE_HEADERS, interactive=False)
            sources_btn = gr.Button("Refresh")

        with gr.Tab("Audit") as audit_tab:
            audit_status = gr.Markdown()
            audit_tbl = gr.Dataframe(headers=views.AUDIT_HEADERS, interactive=False)
            audit_btn = gr.Button("Refresh")

        # Admin tabs (Add data, Access): the API decides who is an admin.
        build_admin_tabs(client, identity)

        def do_search(
            user: str | None, q: str | None, n: float
        ) -> tuple[str, str, str, list[Any], str]:
            v = views.run_search(client, user, q or "", int(n))
            return "", v.status, v.hidden, v.hits, q or ""

        def do_answer(
            user: str | None, q: str | None, n: float
        ) -> tuple[str, str, str, list[Any], str]:
            v = views.run_answer(client, user, q or "", int(n))
            return v.answer_html, v.status, v.hidden, v.hits, q or ""

        def find_entities(user: str | None, q: str | None) -> tuple[str, str, Any, str, list[Any]]:
            v = views.run_entity_search(client, user, q or "")
            return v.status, v.hidden, gr.update(choices=v.choices, value=None), "", v.choices

        def show_entity(
            user: str | None, entity_id: str | None, choices: list[Any]
        ) -> tuple[str, Any, list[Any]]:
            html, related = views.run_entity(client, user, entity_id)
            known = [tuple(c) for c in choices]
            merged = known + [c for c in related if c not in known]
            return html, gr.update(choices=merged, value=entity_id), merged

        def load_ontology(user: str | None) -> tuple[str, str]:
            view = views.run_ontology_schema(client, user)
            return view.status, view.html

        def do_propose() -> str:
            return views.run_proposal(propose, force=True).html

        def load_sources(user: str | None) -> tuple[list[list[Any]], str]:
            return views.sources_rows(client, user)

        def load_audit(user: str | None) -> tuple[list[list[Any]], str]:
            return views.audit_rows(client, user)

        search_outputs = [answer_html, status, hidden, hits_state, last_query]
        search_btn.click(do_search, [identity, query, k], search_outputs)
        answer_btn.click(do_answer, [identity, query, k], search_outputs)
        query.submit(do_search, [identity, query, k], search_outputs)
        graph_outputs = [graph_status, graph_hidden, entity_dd, entity_html, entity_choices]
        graph_btn.click(find_entities, [identity, graph_query], graph_outputs)
        graph_query.submit(find_entities, [identity, graph_query], graph_outputs)
        # .input fires only on a user's pick, so updating the choices cannot loop.
        entity_dd.input(
            show_entity,
            [identity, entity_dd, entity_choices],
            [entity_html, entity_dd, entity_choices],
        )
        ontology_outputs = [onto_status, onto_html]
        onto_btn.click(load_ontology, [identity], ontology_outputs)
        graph_tab.select(load_ontology, [identity], ontology_outputs)
        if propose is not None:
            propose_btn.click(do_propose, None, [propose_html])
        sources_btn.click(load_sources, [identity], [sources_tbl, sources_status])
        audit_btn.click(load_audit, [identity], [audit_tbl, audit_status])
        # Opening a tab always shows current data for the selected identity.
        sources_tab.select(load_sources, [identity], [sources_tbl, sources_status])
        audit_tab.select(load_audit, [identity], [audit_tbl, audit_status])

        # Switching identity re-runs everything as the new user, so nothing the
        # previous identity could see stays on screen (an answer is cleared, not
        # regenerated, because the LLM is slow).
        def on_identity(
            user: str | None, q: str | None, n: float, gq: str | None
        ) -> tuple[Any, ...]:
            q = q or ""
            gq = gq or ""
            s = do_search(user, q, n) if q.strip() else ("", "", "", [], "")
            g = (
                find_entities(user, gq)
                if gq.strip()
                else ("", "", gr.update(choices=[], value=None), "", [])
            )
            onto = load_ontology(user)
            # The proposal result is operator state, not identity state; clear it anyway.
            return (*s, *g, *onto, "", *load_sources(user), *load_audit(user))

        identity.change(
            on_identity,
            [identity, query, k, graph_query],
            [
                *search_outputs,
                *graph_outputs,
                *ontology_outputs,
                propose_html,
                sources_tbl,
                sources_status,
                audit_tbl,
                audit_status,
            ],
        )

        def init() -> Any:
            choices = views.identity_choices(client)
            return gr.update(choices=choices, value=choices[0][1] if choices else None)

        demo.load(init, None, [identity])
    return demo


def proposal_runner(settings: Settings) -> Callable[..., ProposalResult]:
    """A manual proposal pass for the UI button, using this process's config.

    Operator-only (like ``oc ontology propose``): it reads new chunk text
    regardless of access rules and sends it to a loopback Ollama server. It
    writes a candidate file and never applies it.
    """

    def propose(*, force: bool = False) -> ProposalResult:
        from open_context.core.ontology_propose import (
            OntologyProposalError,
            build_proposal_llm,
            propose_from_settings,
        )

        if not settings.database.url:
            raise OntologyProposalError(
                "no database URL in this UI process; start it with the same environment "
                "as the API (uv run --env-file .env oc ui)"
            )
        llm = build_proposal_llm(settings)
        if llm is None:
            raise OntologyProposalError("llm.provider is off")
        try:
            return propose_from_settings(settings, llm, force=force)
        finally:
            close = getattr(llm, "close", None)
            if close is not None:
                close()

    return propose


def build_app(client: OpenContextClient, propose: views.ProposeFn | None = None) -> FastAPI:
    """The UI as an ASGI app: Gradio mounted behind a Host-header check.

    Mounting (instead of ``Blocks.launch``) lets the UI reject unexpected Host
    headers like the API and MCP server do (DNS rebinding; see open_context.net).
    Run history is OFF: Gradio would otherwise keep every call's results in the
    browser (surviving an identity switch). Gradio's own MCP server stays off.

    ``propose`` is an operator action run in this process (not an API route), so
    the demo-identity API never exposes a permission-bypassing write.
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_host_list())
    mounted: FastAPI = gr.mount_gradio_app(
        app,
        build_ui(client, propose),
        path="/",
        css=CSS,
        show_error=False,
        run_history=False,
        footer_links=["gradio", "settings"],
        mcp_server=False,
    )
    return mounted


def run(
    api_url: str,
    host: str = "127.0.0.1",
    port: int = 7860,
    *,
    settings: Settings | None = None,
) -> None:
    """Serve the UI against the API at ``api_url``.

    Pass ``settings`` (same config and environment as the API, including
    ``OC_DATABASE_URL``) to enable the proposal button.
    """
    import uvicorn

    # No usage analytics to third parties unless the operator explicitly opts in.
    os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")
    client = OpenContextClient(httpx.Client(base_url=api_url, timeout=30.0), client_name="ui")
    propose = proposal_runner(settings) if settings is not None and settings.database.url else None
    uvicorn.run(build_app(client, propose), host=host, port=port, log_level="warning")

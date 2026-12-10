"""The "Settings" tab (admins only): which model answers and reads documents (D62).

Like the other tabs it only calls the API: the API decides who is an admin,
validates the choice, saves it and audits the call. The API key is never shown
or entered here; the tab only says whether the API found it in its environment.
"""

from __future__ import annotations

from html import escape
from typing import Any
from urllib.parse import urlsplit

import gradio as gr

from open_context.api_client import ApiError, ApiForbiddenError, OpenContextClient
from open_context.core.models import LLMSettings, LLMSettingsUpdate

NOT_ADMIN = (
    "🔒 Only the **admin** demo identity can change the settings. "
    "Pick *Admin (Data Steward)* in the identity box above."
)
PROVIDERS = [
    ("Local Ollama (on this machine; nothing leaves it)", "ollama"),
    ("OpenAI (cloud; faster)", "openai"),
    ("Off (search only, no answers)", "none"),
]
_LOCAL = ("127.0.0.1", "localhost", "::1")
DEFAULT_MODELS = {"ollama": "qwen2.5:7b", "openai": "gpt-4.1-mini", "none": "qwen2.5:7b"}


def _p(text: str, cls: str = "") -> str:
    return f'<p class="{cls}">{escape(text)}</p>'


def describe(s: LLMSettings) -> str:
    """What the current settings mean, in plain words (HTML)."""
    lines: list[str] = []
    if s.provider == "none":
        lines.append(_p("No model: search works, answers are off."))
    else:
        where = "OpenAI" if s.provider == "openai" else f"Ollama at {s.ollama_url}"
        lines.append(_p(f"Answers use {s.model} ({where})."))
        local = s.provider == "ollama" and urlsplit(s.ollama_url).hostname in _LOCAL
        if s.allow_remote_documents or local:
            lines.append(
                _p("Ontology proposals and finding entities in documents use the same model.")
            )
        else:
            lines.append(
                _p(
                    "Ontology proposals and finding entities in documents are paused: they "
                    "need a local Ollama model, or the box below ticked.",
                    "oc-answer-warn",
                )
            )
    if s.documents_leave_machine:
        lines.append(
            _p(
                "⚠️ Document text, including confidential files (HR, finance, executives), "
                "is sent to this model when new documents are read.",
                "oc-answer-warn",
            )
        )
    if s.provider == "openai" and not s.openai_key_present:
        lines.append(
            _p(
                f"⚠️ {s.openai_key_env} is not set where the API runs: OpenAI calls will "
                "fail. Set it in .env or the system environment and restart.",
                "oc-answer-warn",
            )
        )
    lines.append(
        _p(
            "Saved in the Settings tab." if s.saved_in_ui else "From the config file.",
            "oc-muted",
        )
    )
    return "".join(lines)


def load(client: OpenContextClient, user: str | None) -> tuple[Any, ...]:
    """(status, column visibility, provider, model, allow box, description)."""
    hidden = gr.update(visible=False)
    if not user:
        return "Select a demo identity first.", hidden, None, "", False, ""
    try:
        s = client.llm_settings(user)
    except ApiForbiddenError:
        return NOT_ADMIN, hidden, None, "", False, ""
    except ApiError as e:
        return f"⚠️ {e}", hidden, None, "", False, ""
    return "", gr.update(visible=True), s.provider, s.model, s.allow_remote_documents, describe(s)


def save(
    client: OpenContextClient, user: str | None, provider: str | None, model: str, allow: bool
) -> str:
    """Save the choice; returns HTML for the result line."""
    if not user or provider not in DEFAULT_MODELS:
        return _p("Pick a provider first.", "oc-answer-warn")
    try:
        update = LLMSettingsUpdate(
            provider=provider,  # type: ignore[arg-type]
            model=(model or "").strip() or DEFAULT_MODELS[provider],
            allow_remote_documents=bool(allow),
        )
        s = client.set_llm_settings(user, update)
    except ApiError as e:
        return _p(f"⚠️ {e}", "oc-answer-warn")
    except ValueError:
        return _p("⚠️ The model name is not valid.", "oc-answer-warn")
    return _p(
        "✅ Saved. Answers use it now; the watcher uses it from its next check (≤ 30 s)."
    ) + describe(s)


def build_settings_tab(client: OpenContextClient, identity: gr.Dropdown) -> None:
    """Add the Settings tab to the current ``gr.Blocks``."""
    with gr.Tab("Settings") as tab:
        status = gr.Markdown()
        with gr.Column(visible=False) as col:
            gr.Markdown("### Language model")
            provider = gr.Radio(label="Model", choices=PROVIDERS, value=None)
            model = gr.Textbox(label="Model name", placeholder="qwen2.5:7b or gpt-4.1-mini")
            allow = gr.Checkbox(
                label="Also send document text to this model for ontology proposals and "
                "finding entities in documents (needed for OpenAI; confidential files "
                "are sent too)"
            )
            current = gr.HTML()
            save_btn = gr.Button("Save", variant="primary")
            result = gr.HTML()
            gr.Markdown(
                "The OpenAI key is never entered here: set `OPENAI_API_KEY` in `.env` "
                "or the system environment."
            )

    outputs = [status, col, provider, model, allow, current]

    def refresh(user: str | None) -> tuple[Any, ...]:
        return load(client, user)

    def on_provider(p: str | None, m: str | None) -> Any:
        # Swap the default model name with the provider, keep a custom one.
        if p in DEFAULT_MODELS and (not m or m in DEFAULT_MODELS.values()):
            return DEFAULT_MODELS[p]
        return gr.update()

    def do_save(user: str | None, p: str | None, m: str, a: bool) -> str:
        return save(client, user, p, m, a)

    tab.select(refresh, [identity], outputs)
    provider.input(on_provider, [provider, model], [model])
    save_btn.click(do_save, [identity, provider, model, allow], [result])

    def on_identity(user: str | None) -> tuple[Any, ...]:
        return ("", *refresh(user))

    identity.change(on_identity, [identity], [result, *outputs])

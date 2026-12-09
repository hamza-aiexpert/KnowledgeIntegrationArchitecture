"""Layout and events of the "Add data" and "Access" tabs (admins only).

All decisions are made by the API (admin check, path and rule checks, audit);
``admin_views`` formats what it returns. These tabs show file names and rules,
never document content, and are reloaded (or emptied) whenever the identity
changes.
"""

from __future__ import annotations

from typing import Any

import gradio as gr

from open_context.api_client import OpenContextClient
from open_context.core.parsers import SUPPORTED_EXTENSIONS
from open_context.ui import admin_views as av


def build_admin_tabs(client: OpenContextClient, identity: gr.Dropdown) -> None:
    """Add the two admin tabs to the current ``gr.Blocks``."""
    state = gr.State(None)

    with gr.Tab("Add data") as add_tab:
        add_status = gr.Markdown()
        with gr.Column(visible=False) as add_col:
            gr.Markdown(
                "Pick a folder, choose a file, check who may read it, then press **Add file**."
            )
            add_folder = gr.Dropdown(label="Folder", choices=[], value=None)
            add_file = gr.File(
                label="File",
                file_count="single",
                type="filepath",
                file_types=list(SUPPORTED_EXTENSIONS),
                height=140,
            )
            add_groups = gr.CheckboxGroup(label="Who may read it", choices=[])
            with gr.Accordion("Add specific people", open=False):
                add_people = gr.CheckboxGroup(show_label=False, choices=[])
            add_note = gr.HTML()
            with gr.Accordion("Put it in a new subfolder (optional)", open=False):
                add_new = gr.Textbox(show_label=False, placeholder="e.g. 2027")
            add_btn = gr.Button("Add file", variant="primary")
            add_result = gr.HTML()

    with gr.Tab("Access") as acc_tab:
        acc_status = gr.Markdown()
        with gr.Column(visible=False) as acc_col:
            acc_folder = gr.Dropdown(label="Folder", choices=[], value=None)
            acc_summary = gr.HTML()
            acc_tbl = gr.Dataframe(headers=av.ACCESS_HEADERS, interactive=False)
            gr.Markdown("### Change who can read")
            acc_target = gr.Dropdown(label="What to change", choices=[], value=None)
            acc_groups = gr.CheckboxGroup(label="Who may read it", choices=[])
            with gr.Accordion("Add specific people", open=False):
                acc_people = gr.CheckboxGroup(show_label=False, choices=[])
            acc_check = gr.Button("Check the change")
            acc_preview = gr.HTML()
            acc_save = gr.Button("Yes, save", variant="primary", visible=False)
            acc_result = gr.HTML()
            checked = gr.State(None)

    # -- helpers ------------------------------------------------------------------------

    def folder_view(
        st: Any, key: str | None, *, group_choices: Any = None, people_choices: Any = None
    ) -> tuple[Any, ...]:
        ov = av.from_state(st)
        info = av.folder_info(ov, key)
        target = av.WHOLE_FOLDER if info.targets else None
        groups, people = av.target_readers(ov, key, target)
        g_extra = {} if group_choices is None else {"choices": group_choices}
        p_extra = {} if people_choices is None else {"choices": people_choices}
        return (
            info.summary_html,
            info.rows,
            gr.update(choices=info.targets, value=target),
            gr.update(value=groups, **g_extra),
            gr.update(value=people, **p_extra),
            "",
            gr.update(visible=False),
            None,
        )

    folder_outputs = [
        acc_summary,
        acc_tbl,
        acc_target,
        acc_groups,
        acc_people,
        acc_preview,
        acc_save,
        checked,
    ]

    def refresh(user: str | None, add_key: str | None, acc_key: str | None) -> tuple[Any, ...]:
        loaded = av.load(client, user)
        ov = loaded.overview
        folders = av.folder_choices(ov)
        keys = {v for _, v in folders}
        add_key = add_key if add_key in keys else None
        acc_key = acc_key if acc_key in keys else None
        st = av.overview_state(ov)
        groups, people, note = av.folder_readers(ov, add_key)
        return (
            st,
            loaded.status,
            gr.update(visible=loaded.is_admin),
            gr.update(choices=folders, value=add_key),
            gr.update(choices=av.group_choices(ov), value=groups),
            gr.update(choices=av.people_choices(ov), value=people),
            note,
            loaded.status,
            gr.update(visible=loaded.is_admin),
            gr.update(choices=folders, value=acc_key),
            *folder_view(
                st,
                acc_key,
                group_choices=av.group_choices(ov),
                people_choices=av.people_choices(ov),
            ),
        )

    refresh_outputs = [
        state,
        add_status,
        add_col,
        add_folder,
        add_groups,
        add_people,
        add_note,
        acc_status,
        acc_col,
        acc_folder,
        *folder_outputs,
    ]
    pos = {id(c): i for i, c in enumerate(refresh_outputs)}

    # -- Add data -----------------------------------------------------------------------

    def pick_add_folder(st: Any, key: str | None) -> tuple[Any, ...]:
        groups, people, note = av.folder_readers(av.from_state(st), key)
        return groups, people, note

    def do_upload(
        user: str | None,
        st: Any,
        key: str | None,
        path: str | None,
        groups: list[str] | None,
        people: list[str] | None,
        new: str | None,
        acc_key: str | None,
    ) -> tuple[Any, ...]:
        msg, ok = av.upload_file(client, user, av.from_state(st), key, path, groups, people, new)
        if not ok:  # keep everything as it is so the admin can fix and retry
            return (msg, *(gr.update() for _ in refresh_outputs), gr.update(), gr.update())
        return (msg, *refresh(user, key, acc_key), None, "")

    add_folder.change(pick_add_folder, [state, add_folder], [add_groups, add_people, add_note])
    add_btn.click(
        do_upload,
        [identity, state, add_folder, add_file, add_groups, add_people, add_new, acc_folder],
        [add_result, *refresh_outputs, add_file, add_new],
    )

    # -- Access -------------------------------------------------------------------------

    def pick_target(st: Any, key: str | None, target: str | None) -> tuple[Any, ...]:
        groups, people = av.target_readers(av.from_state(st), key, target)
        return groups, people, "", gr.update(visible=False), None

    def edited() -> tuple[Any, ...]:
        return "", gr.update(visible=False), None

    def change_of(
        st: Any, key: str | None, target: str | None, g: list[str] | None, p: list[str] | None
    ) -> Any:
        return av.make_change(av.from_state(st), key, target, g, p)

    def do_check(
        user: str | None,
        st: Any,
        key: str | None,
        target: str | None,
        g: list[str] | None,
        p: list[str] | None,
    ) -> tuple[Any, ...]:
        change = change_of(st, key, target, g, p)
        html, changes = av.run_preview(client, user, change)
        snap = change.model_dump(mode="json") if changes and not isinstance(change, str) else None
        return html, gr.update(visible=changes), snap, ""

    def do_save(
        user: str | None,
        st: Any,
        key: str | None,
        target: str | None,
        g: list[str] | None,
        p: list[str] | None,
        snap: Any,
        add_key: str | None,
    ) -> tuple[Any, ...]:
        change = change_of(st, key, target, g, p)
        if isinstance(change, str) or snap != change.model_dump(mode="json"):
            out: list[Any] = [gr.update() for _ in refresh_outputs]
            out[pos[id(acc_preview)]] = ""
            out[pos[id(acc_save)]] = gr.update(visible=False)
            out[pos[id(checked)]] = None
            msg = av.warn("The choice changed after the check. Press Check the change again.")
            return (msg, *out)
        html, _ = av.run_save(client, user, change)
        return (html, *refresh(user, add_key, key))

    acc_folder.input(folder_view, [state, acc_folder], folder_outputs)
    acc_target.input(
        pick_target,
        [state, acc_folder, acc_target],
        [acc_groups, acc_people, acc_preview, acc_save, checked],
    )
    acc_groups.input(edited, None, [acc_preview, acc_save, checked])
    acc_people.input(edited, None, [acc_preview, acc_save, checked])
    change_inputs = [state, acc_folder, acc_target, acc_groups, acc_people]
    acc_check.click(
        do_check, [identity, *change_inputs], [acc_preview, acc_save, checked, acc_result]
    )
    acc_save.click(
        do_save,
        [identity, *change_inputs, checked, add_folder],
        [acc_result, *refresh_outputs],
    )

    # -- loading ------------------------------------------------------------------------

    for tab in (add_tab, acc_tab):
        tab.select(refresh, [identity, add_folder, acc_folder], refresh_outputs)

    # A new identity never keeps the previous identity's admin data on screen.
    def on_identity(user: str | None) -> tuple[Any, ...]:
        return ("", "", *refresh(user, None, None))

    identity.change(on_identity, [identity], [add_result, acc_result, *refresh_outputs])

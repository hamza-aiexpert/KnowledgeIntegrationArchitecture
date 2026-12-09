"""View functions for the "Add data" and "Access" tabs (admins only).

Like ``views``, these only call the API and format what it returns. The API
decides who is an admin, checks every path and rule, and audits each call; a
non-admin gets a 403 and this module shows a plain message instead. The admin
screens show file names and access rules, never document content. Every name
that comes from disk is HTML-escaped before it is rendered.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from html import escape
from typing import Any

from open_context.api_client import ApiError, ApiForbiddenError, OpenContextClient
from open_context.core.models import (
    AccessOverview,
    AclChange,
    AclPreview,
    AdminFolder,
    UploadRequest,
)

NOT_ADMIN = (
    "🔒 Only the **admin** demo identity can add files or change who may read them. "
    "Pick *Admin (Data Steward)* in the identity box above."
)
SAME_AS_FOLDER = "Same as the folder (recommended)"
CHOOSE = "Choose groups and people"
ACCESS_HEADERS = ["File", "Who can read it", "Rule comes from", "Demo users who can read it"]
_KEY_SEP = "::"


def folder_key(f: AdminFolder) -> str:
    """Dropdown value for a folder."""
    return f"{f.source_id}{_KEY_SEP}{f.path}"


def find_folder(ov: AccessOverview | None, key: str | None) -> AdminFolder | None:
    """The folder with dropdown value ``key``."""
    if ov is None or not key:
        return None
    return next((f for f in ov.folders if folder_key(f) == key), None)


def folder_choices(ov: AccessOverview | None) -> list[tuple[str, str]]:
    """(label, value) pairs for the folder dropdowns."""
    if ov is None:
        return []
    return [(f"{f.source_id} / {f.path or '(top folder)'}", folder_key(f)) for f in ov.folders]


def principal_choices(ov: AccessOverview | None) -> list[tuple[str, str]]:
    """Checkbox choices: groups (with their members), then single people."""
    if ov is None:
        return []
    out = []
    for p in ov.principals:
        if p.kind == "group":
            members = ", ".join(m.split(" (")[0] for m in p.members) or "nobody yet"
            out.append((f"Group: {p.label} ({members})", p.id))
        else:
            out.append((f"Person: {p.label}", p.id))
    return out


def describe(acl: list[str], ov: AccessOverview | None) -> str:
    """An ACL in plain words, e.g. 'group finance, Dave Kim'. Empty: 'nobody'."""
    if not acl:
        return "nobody"
    labels = {p.id: p.label for p in ov.principals} if ov else {}
    parts = []
    for a in acl:
        kind, _, name = a.partition(":")
        parts.append(f"group {name}" if kind == "group" else labels.get(a, name))
    return ", ".join(parts)


@dataclass
class AdminLoad:
    """Result of loading the admin data for one identity."""

    status: str
    overview: AccessOverview | None = None
    is_admin: bool = False


def load(client: OpenContextClient, user: str | None) -> AdminLoad:
    """Fetch folders and rules; a non-admin gets a message and nothing else."""
    if not user:
        return AdminLoad("Select a demo identity first.")
    try:
        ov = client.access_overview(user)
    except ApiForbiddenError:
        return AdminLoad(NOT_ADMIN)
    except ApiError as e:
        return AdminLoad(f"⚠️ {e}")
    return AdminLoad("", ov, True)


def overview_state(ov: AccessOverview | None) -> dict[str, Any] | None:
    """Store the overview in ``gr.State`` (server-side, per browser session)."""
    return ov.model_dump(mode="json") if ov is not None else None


def from_state(state: dict[str, Any] | None) -> AccessOverview | None:
    """Inverse of ``overview_state``."""
    return AccessOverview.model_validate(state) if state else None


# -- Add data ----------------------------------------------------------------------


def folder_rule_html(ov: AccessOverview | None, key: str | None) -> str:
    """'Files added here can be read by ...' for the Add data tab."""
    f = find_folder(ov, key)
    if f is None:
        return ""
    if f.default_from is None:
        return (
            '<p class="oc-answer-warn">⚠️ No access rule covers this folder yet, so nobody '
            "could read a file here. Choose who may read it below.</p>"
        )
    where = "this folder" if f.default_from == f.path else f"'{f.default_from or 'top folder'}'"
    return (
        f"<p>Files added here can be read by: <b>{escape(describe(f.default, ov))}</b> "
        f'<span class="oc-muted">(rule set in {escape(where)})</span></p>'
    )


def upload_file(
    client: OpenContextClient,
    user: str | None,
    ov: AccessOverview | None,
    key: str | None,
    new_folder: str | None,
    file_path: str | None,
    mode: str | None,
    readers: list[str] | None,
) -> str:
    """Send one file to the API; returns an HTML message."""
    if not user or ov is None:
        return f"<p>{escape(NOT_ADMIN)}</p>"
    f = find_folder(ov, key)
    if f is None:
        return "<p>⚠️ Choose a folder first.</p>"
    if not file_path:
        return "<p>⚠️ Choose a file to add.</p>"
    size = os.path.getsize(file_path)
    if size > ov.max_upload_bytes:
        mb = ov.max_upload_bytes // (1024 * 1024)
        return f"<p>⚠️ The file is larger than the {mb} MB limit.</p>"
    acl: list[str] | None = None
    if mode == CHOOSE:
        acl = list(readers or [])
        if not acl:
            return "<p>⚠️ Tick at least one group or person who may read the file.</p>"
    sub = (new_folder or "").strip().strip("/\\")
    folder = "/".join(p for p in (f.path, sub) if p)
    with open(file_path, "rb") as fh:
        data = base64.b64encode(fh.read()).decode("ascii")
    req = UploadRequest(
        source_id=f.source_id,
        folder=folder,
        filename=os.path.basename(file_path),
        content_base64=data,
        acl=acl,
    )
    try:
        r = client.upload(user, req)
    except ApiError as e:
        return f'<p class="oc-answer-warn">⚠️ {escape(str(e))}</p>'
    names = {p.id.removeprefix("user:"): p.label for p in ov.principals if p.kind == "user"}
    readers_txt = ", ".join(names.get(u, u) for u in r.readers) or "nobody"
    extra = []
    if r.folder_created:
        extra.append("A new folder was created.")
    if r.acl_file_changed:
        extra.append("The folder's access file (_acl.yaml) was updated for you.")
    return (
        '<div class="oc-proposal">'
        f"<p>✅ Added <code>{escape(r.source_id)}/{escape(r.path)}</code>.</p>"
        f"<p>Who can read it: <b>{escape(describe(r.acl, ov))}</b><br>"
        f"Demo users: {escape(readers_txt)}</p>"
        + "".join(f"<p>{escape(x)}</p>" for x in extra)
        + '<p class="oc-muted">It becomes searchable when the watcher picks it up '
        "(about a minute with <code>oc watch</code>), or after <code>oc ingest</code>.</p>"
        "</div>"
    )


# -- Access ------------------------------------------------------------------------


@dataclass
class FolderForm:
    """Initial values of the Access editor for one folder."""

    summary_html: str
    rows: list[list[str]]
    inherit: bool
    default: list[str]
    file_rules: dict[str, list[str]] = field(default_factory=dict)
    file_names: list[str] = field(default_factory=list)
    can_inherit: bool = True


_RULE_WORDS = {
    "file": "its own rule",
    "folder": "this folder",
    "inherited": "parent folder",
    "none": "no rule (nobody)",
}


def folder_form(ov: AccessOverview | None, key: str | None) -> FolderForm:
    """Table and editor values for the selected folder."""
    f = find_folder(ov, key)
    if f is None:
        return FolderForm("", [], False, [])
    names = (
        {p.id.removeprefix("user:"): p.label for p in ov.principals if p.kind == "user"}
        if ov
        else {}
    )
    rows = [
        [
            x.name,
            describe(x.acl, ov),
            _RULE_WORDS[x.rule]
            + (f" ({x.rule_from or 'top folder'})" if x.rule == "inherited" else ""),
            ", ".join(names.get(u, u) for u in x.readers) or "nobody",
        ]
        for x in f.files
    ]
    if f.default_from is None:
        rule = "No rule covers this folder: nobody can read its files."
    elif f.has_manifest:
        rule = f"This folder has its own rule. Default readers: {describe(f.default, ov)}."
    else:
        rule = (
            f"This folder uses the rule of '{f.default_from or 'top folder'}': "
            f"{describe(f.default, ov)}."
        )
    summary = (
        f"<p><b>{escape(f.source_id)} / {escape(f.path or '(top folder)')}</b>: "
        f"{len(f.files)} file(s). {escape(rule)}</p>"
    )
    return FolderForm(
        summary_html=summary,
        rows=rows,
        inherit=not f.has_manifest and f.path != "",
        default=list(f.default),
        file_rules=dict(f.file_rules),
        file_names=[x.name for x in f.files],
        can_inherit=f.path != "",
    )


def make_change(
    ov: AccessOverview | None,
    key: str | None,
    inherit: bool,
    default: list[str] | None,
    file_rules: dict[str, list[str]] | None,
) -> AclChange | None:
    """The change described by the editor, or None if no folder is selected."""
    f = find_folder(ov, key)
    if f is None:
        return None
    if inherit:
        return AclChange(source_id=f.source_id, folder=f.path, inherit=True, version=f.version)
    return AclChange(
        source_id=f.source_id,
        folder=f.path,
        default=list(default or []),
        files={k: list(v) for k, v in (file_rules or {}).items()},
        version=f.version,
    )


def file_rules_html(ov: AccessOverview | None, file_rules: dict[str, list[str]] | None) -> str:
    """The pending per-file exceptions as a list."""
    if not file_rules:
        return '<p class="oc-muted">No file has its own rule: all files use the folder rule.</p>'
    items = "".join(
        f"<li><code>{escape(k)}</code>: {escape(describe(v, ov))}</li>"
        for k, v in sorted(file_rules.items())
    )
    return f"<p>Files with their own rule:</p><ul>{items}</ul>"


def render_preview(preview: AclPreview, ov: AccessOverview | None) -> str:
    """Who gains and who loses access, as escaped HTML."""
    if not preview.changes:
        body = "<p>Nobody gains or loses access with this change.</p>"
    else:
        rows = []
        for c in preview.changes:
            gains = "".join(f"<li>✅ gains: {escape(x)}</li>" for x in c.gains)
            loses = "".join(f"<li>⛔ loses: {escape(x)}</li>" for x in c.loses)
            rows.append(f"<li><b>{escape(c.display_name)}</b><ul>{gains}{loses}</ul></li>")
        body = (
            '<p class="oc-answer-warn">⚠️ Please check: these people gain or lose '
            f"access.</p><ul>{''.join(rows)}</ul>"
        )
    manifest = (
        "<p>The folder's own rule file will be removed; the parent folder's rule applies.</p>"
        if preview.manifest is None
        else "<details><summary>The _acl.yaml that will be saved</summary>"
        f"<pre>{escape(preview.manifest)}</pre></details>"
    )
    return (
        f'<div class="oc-proposal"><p>{preview.files_checked} file(s) checked in '
        f"<code>{escape(preview.source_id)}/{escape(preview.folder or '(top folder)')}</code> "
        f"and its subfolders.</p>{body}{manifest}</div>"
    )


def run_preview(
    client: OpenContextClient, user: str | None, change: AclChange | None, ov: AccessOverview | None
) -> tuple[str, bool]:
    """(HTML, ok) for the Preview button."""
    if not user or change is None:
        return "<p>⚠️ Choose a folder first.</p>", False
    try:
        p = client.preview_acl(user, change)
    except ApiError as e:
        return f'<p class="oc-answer-warn">⚠️ {escape(str(e))}</p>', False
    return render_preview(p, ov), True


def run_save(
    client: OpenContextClient, user: str | None, change: AclChange | None, ov: AccessOverview | None
) -> tuple[str, bool]:
    """(HTML, saved) for the Save button."""
    if not user or change is None:
        return "<p>⚠️ Choose a folder first.</p>", False
    try:
        r = client.set_acl(user, change)
    except ApiError as e:
        return f'<p class="oc-answer-warn">⚠️ {escape(str(e))}</p>', False
    backup = (
        f" The previous file was backed up as <code>{escape(r.backup)}</code>." if r.backup else ""
    )
    return (
        render_preview(r.preview, ov)
        + f"<p>✅ Saved.{backup} Search results follow the new rule after the watcher "
        "re-ingests (about a minute with <code>oc watch</code>), or after "
        "<code>oc ingest</code>.</p>",
        True,
    )

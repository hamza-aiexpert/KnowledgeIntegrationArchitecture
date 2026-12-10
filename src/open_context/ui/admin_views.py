"""View functions for the "Add data" and "Access" tabs (admins only).

Like ``views``, these only call the API and format what it returns. The API
decides who is an admin, checks every path and rule, and audits each call; a
non-admin gets a 403 and this module shows a plain message instead. The admin
screens show file names and access rules, never document content. Every name
that comes from disk is HTML-escaped before it is rendered.

The screens are kept simple on purpose: one "who may read it" choice (groups,
plus single people tucked away), and one change at a time (the whole folder or
one file), checked before it is saved.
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
    PrincipalInfo,
    UploadRequest,
)

NOT_ADMIN = (
    "🔒 Only the **admin** demo identity can add files or change who may read them. "
    "Pick *Admin (Data Steward)* in the identity box above."
)
ACCESS_HEADERS = ["File", "Who can read it"]
WHOLE_FOLDER = "*"
"""Value of the "All files in this folder" choice (no file name starts with '*')."""
_KEY_SEP = "::"


def warn(text: str) -> str:
    return f'<p class="oc-answer-warn">⚠️ {escape(text)}</p>'


# -- loading ---------------------------------------------------------------------------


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


# -- folders and readers ---------------------------------------------------------------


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
    many = len({f.source_id for f in ov.folders}) > 1
    out = []
    for f in ov.folders:
        name = f.path or "(top folder)"
        out.append((f"{f.source_id} / {name}" if many else name, folder_key(f)))
    return out


def _short(display_name: str) -> str:
    return display_name.split(" (")[0]


def _choosable(ov: AccessOverview) -> list[PrincipalInfo]:
    """Principals offered as readers. The admin group and admin-only people are
    hidden (they read no documents) unless an existing rule already uses them."""
    used = {a for f in ov.folders for a in f.default}
    used |= {a for f in ov.folders for acl in f.file_rules.values() for a in acl}
    admin_group = f"group:{ov.admin_group}"
    groups = [p for p in ov.principals if p.kind == "group"]
    in_admin = {m for g in groups if g.id == admin_group for m in g.members}
    in_readers = {m for g in groups if g.id != admin_group for m in g.members}
    admin_only = {
        p.id
        for p in ov.principals
        if p.kind == "user" and p.label in in_admin and p.label not in in_readers
    }
    hidden = ({admin_group} | admin_only) - used
    return [p for p in ov.principals if p.id not in hidden]


def group_choices(ov: AccessOverview | None) -> list[tuple[str, str]]:
    """Groups as checkboxes, each with its members: 'all-staff: Alice, Bob, Carol'."""
    if ov is None:
        return []
    return [
        (f"{p.label}: {', '.join(_short(m) for m in p.members) or 'nobody yet'}", p.id)
        for p in _choosable(ov)
        if p.kind == "group"
    ]


def people_choices(ov: AccessOverview | None) -> list[tuple[str, str]]:
    """Single people as checkboxes."""
    if ov is None:
        return []
    return [(p.label, p.id) for p in _choosable(ov) if p.kind == "user"]


def split(acl: list[str]) -> tuple[list[str], list[str]]:
    """An ACL as (groups, people) for the two checkbox lists."""
    return [a for a in acl if a.startswith("group:")], [a for a in acl if a.startswith("user:")]


def _names(user_ids: list[str], ov: AccessOverview | None) -> str:
    labels = (
        {p.id.removeprefix("user:"): _short(p.label) for p in ov.principals if p.kind == "user"}
        if ov
        else {}
    )
    return ", ".join(labels.get(u, u) for u in user_ids) or "nobody"


def _readers(acl: list[str], ov: AccessOverview | None) -> list[str]:
    """Demo user ids covered by ``acl`` (from the principals' member lists)."""
    if ov is None:
        return []
    covered = {m for p in ov.principals if p.id in set(acl) for m in p.members}
    return [
        p.id.removeprefix("user:") for p in ov.principals if p.kind == "user" and p.label in covered
    ]


# -- Add data --------------------------------------------------------------------------


def folder_readers(ov: AccessOverview | None, key: str | None) -> tuple[list[str], list[str], str]:
    """(groups, people, note) to pre-fill "Who may read it" for a folder."""
    f = find_folder(ov, key)
    if f is None:
        return [], [], ""
    if not f.default:
        return (
            [],
            [],
            ('<p class="oc-muted">Nobody can read files in this folder yet: tick who may.</p>'),
        )
    groups, people = split(f.default)
    return (
        groups,
        people,
        (
            f'<p class="oc-muted">Ticked: who can already read files in this folder '
            f"({escape(_names(_readers(f.default, ov), ov))}).</p>"
        ),
    )


def upload_file(
    client: OpenContextClient,
    user: str | None,
    ov: AccessOverview | None,
    key: str | None,
    file_path: str | None,
    groups: list[str] | None,
    people: list[str] | None,
    new_folder: str | None = None,
) -> tuple[str, bool]:
    """Send one file to the API; returns (HTML message, ok)."""
    if not user or ov is None:
        return f"<p>{escape(NOT_ADMIN)}</p>", False
    f = find_folder(ov, key)
    if f is None:
        return warn("Choose a folder first."), False
    if not file_path:
        return warn("Choose a file to add."), False
    if os.path.getsize(file_path) > ov.max_upload_bytes:
        return warn(f"The file is larger than {ov.max_upload_bytes // (1024 * 1024)} MB."), False
    chosen = [*(groups or []), *(people or [])]
    if not chosen:
        return warn("Tick at least one group or person who may read the file."), False
    # Same readers as the folder: no rule needs to change.
    acl = None if f.default and set(chosen) == set(f.default) else chosen
    sub = (new_folder or "").strip().strip("/\\")
    with open(file_path, "rb") as fh:
        data = base64.b64encode(fh.read()).decode("ascii")
    req = UploadRequest(
        source_id=f.source_id,
        folder="/".join(p for p in (f.path, sub) if p),
        filename=os.path.basename(file_path),
        content_base64=data,
        acl=acl,
    )
    try:
        r = client.upload(user, req)
    except ApiError as e:
        return warn(str(e)), False
    return (
        '<div class="oc-proposal">'
        f"<p>✅ Added <b>{escape(r.path)}</b>. Who can read it: "
        f"<b>{escape(_names(r.readers, ov))}</b>.</p>"
        '<p class="oc-muted">It is usually searchable within a minute or two. If the '
        "folder is still processing a large file (such as a long PDF), it can take a few "
        "minutes more: the Sources tab shows when the folder was last ingested.</p></div>",
        True,
    )


# -- Access ----------------------------------------------------------------------------


@dataclass
class FolderInfo:
    """What the Access tab shows for one folder."""

    summary_html: str
    rows: list[list[str]]
    targets: list[tuple[str, str]] = field(default_factory=list)


def folder_info(ov: AccessOverview | None, key: str | None) -> FolderInfo:
    """Summary line, file table and the "Change who can read" choices."""
    f = find_folder(ov, key)
    if f is None:
        return FolderInfo("", [])
    rows = [[x.name, _names(x.readers, ov)] for x in f.files]
    if not f.default:
        rule = "Nobody can read files here unless a file has its own rule."
    else:
        rule = f"Files here can be read by {_names(_readers(f.default, ov), ov)}"
        rule += "." if f.has_manifest else " (same as the folder above)."
    targets = [("All files in this folder", WHOLE_FOLDER)] + [(x.name, x.name) for x in f.files]
    return FolderInfo(f"<p>{escape(rule)}</p>", rows, targets)


def target_readers(
    ov: AccessOverview | None, key: str | None, target: str | None
) -> tuple[list[str], list[str]]:
    """Current (groups, people) of the folder or of one file, for the checkboxes."""
    f = find_folder(ov, key)
    if f is None or not target:
        return [], []
    if target == WHOLE_FOLDER:
        return split(f.default)
    file = next((x for x in f.files if x.name == target), None)
    return split(file.acl) if file else ([], [])


def make_change(
    ov: AccessOverview | None,
    key: str | None,
    target: str | None,
    groups: list[str] | None,
    people: list[str] | None,
) -> AclChange | str:
    """The change for one target (the whole folder or one file), or an error message."""
    f = find_folder(ov, key)
    if f is None:
        return "Choose a folder first."
    if not target:
        return "Choose what to change: all files or one file."
    chosen = [*(groups or []), *(people or [])]
    if not chosen:
        return "Tick at least one group or person."
    default = list(f.default)
    files = {k: list(v) for k, v in f.file_rules.items()}
    if target == WHOLE_FOLDER:
        default = chosen
    elif set(chosen) == set(default):
        files.pop(target, None)  # same as the folder: no special rule needed
    else:
        files[target] = chosen
    return AclChange(
        source_id=f.source_id, folder=f.path, default=default, files=files, version=f.version
    )


def render_preview(preview: AclPreview) -> str:
    """Who will start or stop being able to read which files, as escaped HTML."""
    if not preview.changes:
        return "<p>Nothing changes: the same people can read the same files.</p>"
    items = []
    for c in preview.changes:
        name = escape(_short(c.display_name))
        if c.gains:
            items.append(
                f"<li>✅ <b>{name}</b> will be able to read: {escape(', '.join(c.gains))}</li>"
            )
        if c.loses:
            items.append(
                f"<li>⛔ <b>{name}</b> will no longer be able to read: "
                f"{escape(', '.join(c.loses))}</li>"
            )
    return f'<div class="oc-proposal"><p>Please check:</p><ul>{"".join(items)}</ul></div>'


def run_preview(
    client: OpenContextClient, user: str | None, change: AclChange | str
) -> tuple[str, bool]:
    """(HTML, something_changes) for the "Check" button."""
    if isinstance(change, str):
        return warn(change), False
    if not user:
        return f"<p>{escape(NOT_ADMIN)}</p>", False
    try:
        p = client.preview_acl(user, change)
    except ApiError as e:
        return warn(str(e)), False
    return render_preview(p), bool(p.changes)


def run_save(
    client: OpenContextClient, user: str | None, change: AclChange | str
) -> tuple[str, bool]:
    """(HTML, saved) for the "Yes, save" button."""
    if isinstance(change, str):
        return warn(change), False
    if not user:
        return f"<p>{escape(NOT_ADMIN)}</p>", False
    try:
        client.set_acl(user, change)
    except ApiError as e:
        return warn(str(e)), False
    return (
        "<p>✅ Saved. Search follows the new rule after the next ingest, usually within a "
        "minute or two. "
        '<span class="oc-muted">(The old rule was backed up.)</span></p>',
        True,
    )

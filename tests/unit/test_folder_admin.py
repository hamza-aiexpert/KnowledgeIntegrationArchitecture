"""FolderAdmin: uploads and access-rule changes stay safe and match ingestion."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
import yaml

from open_context.core.config import AdminConfig, FolderSourceConfig, Settings
from open_context.core.connectors.folder import FolderConnector
from open_context.core.folder_admin import (
    AdminConflictError,
    AdminRequestError,
    FolderAdmin,
)
from open_context.core.identity import IdentityDirectory
from open_context.core.models import AclChange, Identity, UploadRequest

USERS = {
    "alice": Identity(user_id="alice", display_name="Alice", groups=("engineering", "all-staff")),
    "bob": Identity(user_id="bob", display_name="Bob", groups=("hr", "all-staff")),
    "dave": Identity(user_id="dave", display_name="Dave", groups=("contractors",)),
    "admin": Identity(user_id="admin", display_name="Admin", groups=("admins",)),
}


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "docs"
    (root / "eng" / "deep").mkdir(parents=True)
    (root / "open").mkdir()
    (root / "_acl.yaml").write_text("default: [group:all-staff]\n", encoding="utf-8")
    (root / "eng" / "_acl.yaml").write_text(
        "default: [group:engineering]\nfiles:\n  shared.md: [group:all-staff]\n",
        encoding="utf-8",
    )
    (root / "readme.md").write_text("# Readme\n", encoding="utf-8")
    (root / "eng" / "design.md").write_text("# Design\n", encoding="utf-8")
    (root / "eng" / "shared.md").write_text("# Shared\n", encoding="utf-8")
    (root / "eng" / "deep" / "notes.md").write_text("# Notes\n", encoding="utf-8")
    (root / "open" / "faq.md").write_text("# FAQ\n", encoding="utf-8")
    return root


@pytest.fixture
def admin(tree: Path, tmp_path: Path) -> FolderAdmin:
    settings = Settings(
        sources=[FolderSourceConfig(id="docs", path=tree)],
        admin=AdminConfig(max_upload_mb=1, backup_dir=tmp_path / "backups"),
    )
    return FolderAdmin(settings, IdentityDirectory(USERS))


def _folder(admin: FolderAdmin, path: str):  # type: ignore[no-untyped-def]
    return next(f for f in admin.overview().folders if f.path == path)


def _acl(root: Path, rel: str) -> tuple[str, ...]:
    return FolderConnector("docs", root).acl_for(root / rel)


# -- overview ---------------------------------------------------------------------------


def test_overview_reports_rules_and_readers(admin: FolderAdmin) -> None:
    eng = _folder(admin, "eng")
    files = {f.name: f for f in eng.files}
    assert files["design.md"].rule == "folder" and files["design.md"].readers == ["alice"]
    assert files["shared.md"].rule == "file"
    assert set(files["shared.md"].readers) == {"alice", "bob"}
    deep = _folder(admin, "eng/deep")
    assert deep.files[0].rule == "inherited" and deep.files[0].rule_from == "eng"
    assert not deep.has_manifest and deep.version == "none"


def test_overview_never_contains_file_content(admin: FolderAdmin) -> None:
    dumped = admin.overview().model_dump_json()
    assert "# Design" not in dumped and "# Readme" not in dumped


def test_principals_list_groups_and_users(admin: FolderAdmin) -> None:
    ids = {p.id for p in admin.principals()}
    assert {"group:all-staff", "group:contractors", "user:dave"} <= ids


# -- preview and apply ------------------------------------------------------------------


def test_preview_lists_gains_and_losses_without_writing(admin: FolderAdmin, tree: Path) -> None:
    before = (tree / "eng" / "_acl.yaml").read_bytes()
    v = _folder(admin, "eng").version
    p = admin.preview(
        AclChange(source_id="docs", folder="eng", default=["group:all-staff"], version=v)
    )
    by_user = {c.user_id: c for c in p.changes}
    # bob gains the folder default and the inherited subfolder file; drops shared.md rule
    assert "eng/design.md" in by_user["bob"].gains
    assert "eng/deep/notes.md" in by_user["bob"].gains
    assert "dave" not in by_user
    assert (tree / "eng" / "_acl.yaml").read_bytes() == before


def test_apply_writes_backup_and_bumps_version(admin: FolderAdmin, tree: Path) -> None:
    v = _folder(admin, "eng").version
    change = AclChange(
        source_id="docs",
        folder="eng",
        default=["group:engineering"],
        files={"design.md": ["group:engineering", "user:dave"]},
        version=v,
    )
    preview, new_v, backup = admin.apply(change)
    assert new_v != v and backup is not None
    assert [c.user_id for c in preview.changes] == ["bob", "dave"]  # bob loses shared.md
    assert _acl(tree, "eng/design.md") == ("group:engineering", "user:dave")
    assert _acl(tree, "eng/shared.md") == ("group:engineering",)
    backups = list((tree.parent / "backups" / "docs" / "eng").iterdir())
    assert len(backups) == 1 and b"shared.md" in backups[0].read_bytes()
    assert not [p for p in (tree / "eng").iterdir() if p.name.startswith(".")]


def test_rule_for_a_missing_file_is_kept_unchanged(admin: FolderAdmin, tree: Path) -> None:
    """A deleted file's rule must not block edits, and must not be dropped or loosened."""
    (tree / "eng" / "shared.md").unlink()
    eng = _folder(admin, "eng")
    assert eng.file_rules == {"shared.md": ["group:all-staff"]}
    for files in (eng.file_rules, {}):  # sent back unchanged, or left out
        admin.apply(
            AclChange(
                source_id="docs",
                folder="eng",
                default=["group:engineering", "user:bob"],
                files=files,
                version=_folder(admin, "eng").version,
            )
        )
        assert _folder(admin, "eng").file_rules == {"shared.md": ["group:all-staff"]}
    with pytest.raises(AdminRequestError, match="no such file"):
        admin.preview(
            AclChange(
                source_id="docs",
                folder="eng",
                default=["group:engineering"],
                files={"shared.md": ["group:hr"]},
                version=_folder(admin, "eng").version,
            )
        )


def test_apply_refuses_stale_version(admin: FolderAdmin) -> None:
    change = AclChange(source_id="docs", folder="eng", default=["group:hr"], version="none")
    with pytest.raises(AdminConflictError):
        admin.apply(change)


def test_apply_rejects_unknown_principal_and_missing_file(admin: FolderAdmin) -> None:
    v = _folder(admin, "eng").version
    with pytest.raises(AdminRequestError, match="unknown"):
        admin.preview(
            AclChange(source_id="docs", folder="eng", default=["group:nobody"], version=v)
        )
    with pytest.raises(AdminRequestError, match="no such file"):
        admin.preview(
            AclChange(
                source_id="docs",
                folder="eng",
                default=["group:engineering"],
                files={"ghost.md": ["group:hr"]},
                version=v,
            )
        )


def test_inherit_removes_manifest_and_root_cannot_inherit(admin: FolderAdmin, tree: Path) -> None:
    v = _folder(admin, "eng").version
    admin.apply(AclChange(source_id="docs", folder="eng", inherit=True, version=v))
    assert not (tree / "eng" / "_acl.yaml").exists()
    assert _acl(tree, "eng/design.md") == ("group:all-staff",)
    with pytest.raises(AdminRequestError, match="top folder"):
        admin.preview(
            AclChange(source_id="docs", folder="", inherit=True, version=_folder(admin, "").version)
        )


@pytest.mark.parametrize("folder", ["../x", "eng/../../x", ".hidden", "a/" * 8, "C:/x", ".."])
def test_folder_paths_stay_inside_source(admin: FolderAdmin, folder: str) -> None:
    with pytest.raises(AdminRequestError):
        admin.preview(AclChange(source_id="docs", folder=folder, version="none"))


def test_unknown_source_is_rejected(admin: FolderAdmin) -> None:
    with pytest.raises(AdminRequestError, match="unknown"):
        admin.preview(AclChange(source_id="nope", version="none"))


# -- uploads ----------------------------------------------------------------------------


def _up(admin: FolderAdmin, folder: str, name: str, acl: list[str] | None = None, text="x"):  # type: ignore[no-untyped-def]
    return admin.upload(
        UploadRequest(
            source_id="docs", folder=folder, filename=name, content_base64=_b64(text), acl=acl
        )
    )


def test_upload_with_folder_rule(admin: FolderAdmin, tree: Path) -> None:
    r = _up(admin, "eng", "new.md")
    assert r.acl == ["group:engineering"] and r.readers == ["alice"]
    assert not r.acl_file_changed and (tree / "eng" / "new.md").read_text() == "x"


def test_upload_with_own_rule_adds_file_entry(admin: FolderAdmin, tree: Path) -> None:
    r = _up(admin, "eng", "ext.md", ["user:dave"])
    assert r.acl_file_changed and r.readers == ["dave"]
    assert _acl(tree, "eng/design.md") == ("group:engineering",)  # others unchanged


def test_upload_into_folder_without_manifest_keeps_inherited_default(
    admin: FolderAdmin, tree: Path
) -> None:
    _up(admin, "eng/deep", "secret.md", ["group:hr"])
    data = yaml.safe_load((tree / "eng" / "deep" / "_acl.yaml").read_text())
    assert data["default"] == ["group:engineering"]
    assert _acl(tree, "eng/deep/notes.md") == ("group:engineering",)
    assert _acl(tree, "eng/deep/secret.md") == ("group:hr",)


def test_upload_creates_new_folder_with_its_rule(admin: FolderAdmin, tree: Path) -> None:
    r = _up(admin, "facilities/2027", "plan.md", ["group:hr"])
    assert r.folder_created and r.path == "facilities/2027/plan.md"
    assert _acl(tree, "facilities/2027/plan.md") == ("group:hr",)


def test_upload_new_folder_without_acl_uses_parent_rule(admin: FolderAdmin) -> None:
    r = _up(admin, "misc", "a.md")
    assert r.acl == ["group:all-staff"]


def test_upload_never_overwrites(admin: FolderAdmin, tree: Path) -> None:
    with pytest.raises(AdminConflictError):
        _up(admin, "eng", "design.md", text="evil")
    assert (tree / "eng" / "design.md").read_text() == "# Design\n"


@pytest.mark.parametrize(
    "name", ["../x.md", "a/b.md", "..\\x.md", ".hidden.md", "_acl.yaml", "run.exe", "x.py"]
)
def test_upload_rejects_bad_names(admin: FolderAdmin, name: str) -> None:
    with pytest.raises(AdminRequestError):
        _up(admin, "", name)


def test_upload_rejects_too_large_empty_and_bad_base64(admin: FolderAdmin) -> None:
    with pytest.raises(AdminRequestError, match="larger"):
        _up(admin, "", "big.txt", text="a" * (1024 * 1024 + 1))
    with pytest.raises(ValueError):  # rejected by the request model already
        _up(admin, "", "e.txt", text="")
    with pytest.raises(AdminRequestError):
        admin.upload(
            UploadRequest(source_id="docs", filename="b.txt", content_base64="!!not base64!!")
        )


def test_upload_rejects_empty_or_unknown_acl(admin: FolderAdmin) -> None:
    with pytest.raises(AdminRequestError, match="at least one"):
        _up(admin, "", "a.md", [])
    with pytest.raises(AdminRequestError, match="unknown"):
        _up(admin, "", "a.md", ["group:ghosts"])


def test_upload_without_any_rule_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "bare"
    root.mkdir()
    settings = Settings(
        sources=[FolderSourceConfig(id="bare", path=root)],
        admin=AdminConfig(backup_dir=tmp_path / "b"),
    )
    adm = FolderAdmin(settings, IdentityDirectory(USERS))
    with pytest.raises(AdminRequestError, match="nobody"):
        adm.upload(UploadRequest(source_id="bare", filename="a.md", content_base64=_b64("x")))
    assert not (root / "a.md").exists()

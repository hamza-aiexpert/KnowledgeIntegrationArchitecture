from pathlib import Path

import pytest

from open_context.core.connectors.folder import AclManifestError, FolderConnector


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    _write(tmp_path / "_acl.yaml", "default: [group:all-staff]\n")
    _write(tmp_path / "top.md", "# Top")
    _write(
        tmp_path / "hr" / "_acl.yaml",
        "default: [group:hr]\nfiles:\n  shared.md: [group:hr, group:executives]\n",
    )
    _write(tmp_path / "hr" / "private.md", "# P")
    _write(tmp_path / "hr" / "shared.md", "# S")
    _write(tmp_path / "hr" / "sub" / "nested.txt", "nested")  # inherits hr default
    _write(tmp_path / "hr" / "image.png", "not supported")
    return tmp_path


def test_acl_resolution(tree: Path) -> None:
    docs = {d.metadata["relative_path"]: d for d in FolderConnector("s", tree).iter_documents()}
    assert set(docs) == {"top.md", "hr/private.md", "hr/shared.md", "hr/sub/nested.txt"}
    assert docs["top.md"].acl == ("group:all-staff",)
    assert docs["hr/private.md"].acl == ("group:hr",)
    assert docs["hr/shared.md"].acl == ("group:hr", "group:executives")
    assert docs["hr/sub/nested.txt"].acl == ("group:hr",)
    assert docs["top.md"].uri == "file://s/top.md"
    assert docs["top.md"].modified_at.tzinfo is not None


def test_file_override_only_applies_in_its_own_folder(tree: Path) -> None:
    _write(tree / "hr" / "sub" / "shared.md", "# other file with same name")
    docs = {d.metadata["relative_path"]: d for d in FolderConnector("s", tree).iter_documents()}
    assert docs["hr/sub/shared.md"].acl == ("group:hr",)


def test_default_deny_without_manifest(tmp_path: Path) -> None:
    _write(tmp_path / "a.md", "# A")
    (doc,) = FolderConnector("s", tmp_path).iter_documents()
    assert doc.acl == ()


def test_malformed_manifest_raises(tmp_path: Path) -> None:
    _write(tmp_path / "_acl.yaml", "default: [everyone]\n")
    _write(tmp_path / "a.md", "# A")
    with pytest.raises(AclManifestError):
        list(FolderConnector("s", tmp_path).iter_documents())


def test_sample_data_acls() -> None:
    root = Path(__file__).resolve().parents[2] / "sample_data" / "docs"
    docs = {d.metadata["relative_path"]: d.acl for d in FolderConnector("s", root).iter_documents()}
    assert docs["exec/acquisition_plan_project_falcon.md"] == ("group:executives",)
    assert docs["legacy/unassigned_notes.md"] == ()
    assert docs["engineering/onboarding_checklist.txt"] == (
        "group:engineering",
        "group:contractors",
    )

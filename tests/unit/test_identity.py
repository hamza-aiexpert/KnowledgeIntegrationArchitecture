from pathlib import Path

import pytest
from pydantic import ValidationError

from open_context.core.identity import IdentityDirectory, UnknownUserError

REPO = Path(__file__).resolve().parents[2]


def test_sample_directory_has_distinct_users() -> None:
    d = IdentityDirectory.from_yaml(REPO / "sample_data" / "users.yaml")
    users = d.list_users()
    assert len(users) >= 3
    assert len({u.groups for u in users}) == len(users)
    assert d.resolve("dave").principals == ("user:dave", "group:contractors")


def test_unknown_user() -> None:
    d = IdentityDirectory.from_yaml(REPO / "sample_data" / "users.yaml")
    with pytest.raises(UnknownUserError):
        d.resolve("mallory")


def test_invalid_group_name_rejected(tmp_path: Path) -> None:
    p = tmp_path / "u.yaml"
    p.write_text("users: {x: {display_name: X, groups: ['Bad Group']}}")
    with pytest.raises(ValidationError):
        IdentityDirectory.from_yaml(p)

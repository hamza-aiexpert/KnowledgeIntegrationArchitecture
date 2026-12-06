from datetime import datetime

import pytest
from pydantic import ValidationError

from open_context.core.models import Identity, Location, RawDocument


def _raw(**kw: object) -> RawDocument:
    base: dict[str, object] = {
        "uri": "u",
        "title": "t",
        "media_type": "text/plain",
        "modified_at": "2026-01-01T00:00:00Z",
        "acl": ["group:hr"],
        "data": b"x",
    }
    base.update(kw)
    return RawDocument.model_validate(base)


@pytest.mark.parametrize("bad", ["hr", "group:", "Group:hr", "role:hr", "group:HR", "user:a b"])
def test_invalid_principals_rejected(bad: str) -> None:
    with pytest.raises(ValidationError):
        _raw(acl=[bad])


def test_naive_timestamps_rejected() -> None:
    with pytest.raises(ValidationError):
        _raw(modified_at=datetime(2026, 1, 1))


def test_identity_principals() -> None:
    ident = Identity(user_id="alice", display_name="A", groups=("engineering", "all-staff"))
    assert ident.principals == ("user:alice", "group:engineering", "group:all-staff")


def test_location_describe() -> None:
    assert Location().describe() == "whole document"
    assert Location(page=2, heading_path=("Policy", "Hotels")).describe() == "p. 2, Policy > Hotels"

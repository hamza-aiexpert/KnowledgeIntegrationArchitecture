import pytest

from open_context.core.models import Identity
from open_context.core.policy import (
    InvalidPrincipalError,
    PrincipalOverlapPolicy,
    validate_principals,
)


def test_validate_principals_accepts_and_rejects() -> None:
    assert validate_principals(["user:a", "group:b-c.d_e"]) == ("user:a", "group:b-c.d_e")
    for bad in (["group:x' OR 1=1 --"], ["*"], ["group:"], ["GROUP:hr"], ["hr"]):
        with pytest.raises(InvalidPrincipalError):
            validate_principals(bad)


def test_policy_rejects_identity_with_malformed_group() -> None:
    ident = Identity(user_id="eve", display_name="Eve", groups=("Admins",))
    with pytest.raises(InvalidPrincipalError):
        PrincipalOverlapPolicy().principals_for(ident)


def test_empty_acl_is_readable_by_nobody() -> None:
    ident = Identity(user_id="a", display_name="A", groups=("g",))
    assert not PrincipalOverlapPolicy().can_read(ident, ())
    assert PrincipalOverlapPolicy().can_read(ident, ("user:a",))

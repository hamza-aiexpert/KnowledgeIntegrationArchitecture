"""Access policy: the single place that decides which principals a caller holds.

Every content-returning query in the core takes the principals produced here and
applies them inside SQL. Nothing else in the codebase may construct principals
for a caller.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from pydantic import TypeAdapter, ValidationError

from open_context.core.models import Identity, Principal

_PRINCIPALS: TypeAdapter[tuple[Principal, ...]] = TypeAdapter(tuple[Principal, ...])


class InvalidPrincipalError(ValueError):
    """A principal string is malformed (and must never reach a query)."""


def validate_principals(principals: Iterable[str]) -> tuple[str, ...]:
    """Return ``principals`` as a tuple, raising if any is malformed."""
    try:
        return _PRINCIPALS.validate_python(tuple(principals))
    except ValidationError as e:
        raise InvalidPrincipalError(str(e)) from None


class PrincipalOverlapPolicy:
    """A caller may read an item iff the item's ACL shares at least one principal.

    Principals are ``user:<id>`` plus ``group:<g>`` for each group the identity
    directory resolved for the caller. An empty ACL is readable by nobody.
    """

    def principals_for(self, identity: Identity) -> tuple[str, ...]:
        """See ``AccessPolicy.principals_for``."""
        return validate_principals(identity.principals)

    def can_read(self, identity: Identity, acl: Sequence[str]) -> bool:
        """See ``AccessPolicy.can_read``."""
        return bool(set(self.principals_for(identity)) & set(acl))

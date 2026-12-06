"""Demo identity directory: maps a user id to display name and groups.

This is NOT authentication. A caller names a user id; group membership is always
resolved here, server-side, so a client can never grant itself a group.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, TypeAdapter

from open_context.core.models import Identity, Principal

_PRINCIPALS: TypeAdapter[tuple[Principal, ...]] = TypeAdapter(tuple[Principal, ...])


class UnknownUserError(LookupError):
    """Raised when a caller names a user that is not in the directory."""


class _UserEntry(BaseModel):
    display_name: str
    groups: list[str] = Field(default_factory=list)


class _DirectoryFile(BaseModel):
    users: dict[str, _UserEntry]


class IdentityDirectory:
    """In-memory user directory loaded from YAML."""

    def __init__(self, users: dict[str, Identity]) -> None:
        self._users = users

    @classmethod
    def from_yaml(cls, path: Path) -> IdentityDirectory:
        """Load ``users: {id: {display_name, groups}}`` from ``path``."""
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        parsed = _DirectoryFile.model_validate(raw)
        users = {
            uid: Identity(user_id=uid, display_name=e.display_name, groups=tuple(e.groups))
            for uid, e in parsed.users.items()
        }
        # Validate every principal format once, at load time.
        for ident in users.values():
            _PRINCIPALS.validate_python(ident.principals)
        return cls(users)

    def resolve(self, user_id: str) -> Identity:
        """Return the identity for ``user_id`` or raise ``UnknownUserError``."""
        try:
            return self._users[user_id]
        except KeyError:
            raise UnknownUserError(user_id) from None

    def list_users(self) -> list[Identity]:
        """All demo users, sorted by id."""
        return [self._users[k] for k in sorted(self._users)]

"""Golden evaluation set: questions, expected sources and forbidden content."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, Field, model_validator


class Expectation(BaseModel):
    """What a good answer looks like for one case."""

    uri: str
    """Source URI of the document that should be retrieved."""
    answer: str | None = None
    """Text that should appear in a retrieved passage of that document."""
    stale: bool | None = None
    """For staleness cases: the expected ``freshness.is_stale`` of that hit."""


class Case(BaseModel):
    """One question asked as one demo user."""

    id: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]
    kind: Literal["retrieval", "staleness", "permission"]
    user: str
    question: Annotated[str, Field(min_length=1)]
    k: Annotated[int, Field(gt=0)] | None = None
    expect: Expectation | None = None
    forbidden: list[str] = Field(default_factory=list)
    """Source URIs this user must never receive for this question."""

    @model_validator(mode="after")
    def _consistent(self) -> Case:
        if self.kind in ("retrieval", "staleness") and self.expect is None:
            raise ValueError(f"{self.id}: {self.kind} cases need `expect`")
        if self.kind == "staleness" and (self.expect is None or self.expect.stale is None):
            raise ValueError(f"{self.id}: staleness cases need `expect.stale`")
        if self.expect is not None and self.expect.uri in self.forbidden:
            raise ValueError(f"{self.id}: expected document is also forbidden")
        return self


class Defaults(BaseModel):
    """Defaults applied to every case."""

    k: Annotated[int, Field(gt=0)] = 5


class GoldenSet(BaseModel):
    """The whole evaluation set."""

    defaults: Defaults = Field(default_factory=Defaults)
    canaries: dict[str, list[str]] = Field(default_factory=dict)
    """Canary string -> users allowed to see it (anyone else seeing it is a violation)."""
    cases: Annotated[list[Case], Field(min_length=1)]

    @model_validator(mode="after")
    def _unique_ids(self) -> GoldenSet:
        ids = [c.id for c in self.cases]
        if dupes := sorted({i for i in ids if ids.count(i) > 1}):
            raise ValueError(f"duplicate case ids: {dupes}")
        return self

    def k_for(self, case: Case) -> int:
        """Effective result count for ``case``."""
        return case.k or self.defaults.k

    @classmethod
    def load(cls, path: Path) -> GoldenSet:
        """Load and validate a golden YAML file."""
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))

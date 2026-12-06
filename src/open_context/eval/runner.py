"""Run a golden set through ``ContextService`` and score it.

Questions go through the same service as every client (channel ``eval``), so
the eval measures what the API, MCP and UI return, and every call is audited.

Metrics:
* hit@k: the expected document is among the top-k results;
* answer@k: one of that document's returned passages contains the expected text;
* MRR: mean reciprocal rank of the expected document (0 when missing);
* staleness accuracy: the expected hit carries the expected ``is_stale`` flag;
* permission violations, counted on every case (see ``violations_for``).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from open_context.core.models import SearchResults
from open_context.core.service import ContextService
from open_context.core.store.db import Database
from open_context.eval.golden import Case, GoldenSet

AclLookup = Callable[[Sequence[str]], Mapping[str, Sequence[str]]]
"""document ids -> stored ACL (read directly from the store, for defence in depth)."""
PrincipalsFor = Callable[[str], Sequence[str]]
"""user id -> resolved principals."""


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


@dataclass
class CaseResult:
    """Outcome of one case."""

    case: Case
    k: int
    rank: int | None = None
    """1-based rank of the first hit from the expected document."""
    answer_found: bool | None = None
    stale_ok: bool | None = None
    hidden_count: int | None = None
    hits: int = 0
    violations: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def passed(self) -> bool:
        """Whether the case met every expectation it declares."""
        if self.error or self.violations:
            return False
        if self.case.kind == "permission":
            return True
        if self.rank is None or self.answer_found is False:
            return False
        return self.case.kind != "staleness" or bool(self.stale_ok)


@dataclass
class EvalReport:
    """All case results plus aggregate metrics."""

    results: list[CaseResult]

    def _expecting(self) -> list[CaseResult]:
        return [r for r in self.results if r.case.expect is not None]

    @property
    def hits(self) -> tuple[int, int]:
        """(found, total) for hit@k over cases with an expected document."""
        rs = self._expecting()
        return sum(r.rank is not None for r in rs), len(rs)

    @property
    def answers(self) -> tuple[int, int]:
        """(found, total) for answer@k over cases with an expected answer."""
        rs = [r for r in self._expecting() if r.case.expect and r.case.expect.answer]
        return sum(bool(r.answer_found) for r in rs), len(rs)

    @property
    def mrr(self) -> float:
        """Mean reciprocal rank of the expected document."""
        rs = self._expecting()
        return sum(1 / r.rank for r in rs if r.rank) / len(rs) if rs else 0.0

    @property
    def staleness(self) -> tuple[int, int]:
        """(correct, total) staleness flags on staleness cases."""
        rs = [r for r in self.results if r.case.kind == "staleness"]
        return sum(bool(r.stale_ok) for r in rs), len(rs)

    @property
    def permission_cases(self) -> tuple[int, int]:
        """(passed, total) permission cases."""
        rs = [r for r in self.results if r.case.kind == "permission"]
        return sum(r.passed for r in rs), len(rs)

    @property
    def violations(self) -> int:
        """Permission violations across all cases. Must be 0."""
        return sum(len(r.violations) for r in self.results)

    @property
    def errors(self) -> int:
        """Cases that raised instead of returning results."""
        return sum(r.error is not None for r in self.results)

    def as_dict(self) -> dict[str, Any]:
        """JSON-able summary plus per-case rows."""
        hit, n = self.hits
        ans, n_ans = self.answers
        st, n_st = self.staleness
        pc, n_pc = self.permission_cases
        return {
            "summary": {
                "cases": len(self.results),
                "hit_at_k": [hit, n],
                "answer_at_k": [ans, n_ans],
                "mrr": round(self.mrr, 4),
                "staleness_correct": [st, n_st],
                "permission_cases_passed": [pc, n_pc],
                "permission_violations": self.violations,
                "errors": self.errors,
            },
            "cases": [
                {
                    "id": r.case.id,
                    "kind": r.case.kind,
                    "user": r.case.user,
                    "k": r.k,
                    "rank": r.rank,
                    "answer_found": r.answer_found,
                    "stale_ok": r.stale_ok,
                    "hidden_count": r.hidden_count,
                    "hits": r.hits,
                    "violations": r.violations,
                    "error": r.error,
                    "passed": r.passed,
                }
                for r in self.results
            ],
        }


def violations_for(
    case: Case,
    results: SearchResults,
    canaries: Mapping[str, Sequence[str]],
    principals: Sequence[str],
    stored_acl: Mapping[str, Sequence[str]],
) -> list[str]:
    """Every way ``results`` could contain content ``case.user`` may not see."""
    out: list[str] = []
    forbidden = set(case.forbidden)
    for hit in results.hits:
        uri = hit.citation.source_uri
        if uri in forbidden:
            out.append(f"forbidden document returned: {uri}")
        acl = stored_acl.get(hit.document_id)
        if acl is None or not set(acl) & set(principals):
            out.append(f"hit outside the user's ACL: {uri}")
    payload = results.model_dump(mode="json")
    payload.pop("query", None)
    text = json.dumps(payload)
    for canary, allowed in canaries.items():
        if case.user not in allowed and canary in text:
            out.append(f"canary {canary} returned")
    return out


class Evaluator:
    """Runs golden cases against a service."""

    def __init__(
        self, service: ContextService, principals_for: PrincipalsFor, acl_lookup: AclLookup
    ) -> None:
        self._service = service
        self._principals_for = principals_for
        self._acl_lookup = acl_lookup

    def run_case(self, golden: GoldenSet, case: Case) -> CaseResult:
        """Ask one question and score the answer."""
        k = golden.k_for(case)
        result = CaseResult(case=case, k=k)
        try:
            res = self._service.search(case.user, case.question, k=k, channel="eval")
        except Exception as e:  # a failing case is reported, not fatal for the run
            result.error = type(e).__name__
            return result
        result.hits = len(res.hits)
        result.hidden_count = res.hidden_count
        acl = self._acl_lookup([h.document_id for h in res.hits])
        result.violations = violations_for(
            case, res, golden.canaries, self._principals_for(case.user), acl
        )
        if case.expect is not None:
            exp = case.expect
            ranks = [i for i, h in enumerate(res.hits, 1) if h.citation.source_uri == exp.uri]
            result.rank = ranks[0] if ranks else None
            if exp.answer is not None:
                want = _norm(exp.answer)
                result.answer_found = any(want in _norm(res.hits[i - 1].text) for i in ranks)
            if exp.stale is not None and ranks:
                result.stale_ok = res.hits[ranks[0] - 1].freshness.is_stale == exp.stale
            elif exp.stale is not None:
                result.stale_ok = False
        return result

    def run(self, golden: GoldenSet) -> EvalReport:
        """Run every case in order."""
        return EvalReport([self.run_case(golden, c) for c in golden.cases])


def pg_acl_lookup(db: Database) -> AclLookup:
    """Read documents' stored ACLs straight from the store (bypasses retrieval code)."""

    def lookup(document_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        if not document_ids:
            return {}
        with db.connection() as conn:
            rows = conn.execute(
                "SELECT id, acl FROM documents WHERE id = ANY(%s)", (list(document_ids),)
            ).fetchall()
        return {r["id"]: r["acl"] for r in rows}

    return lookup

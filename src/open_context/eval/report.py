"""Plain-text table for an ``EvalReport`` (no extra dependencies)."""

from __future__ import annotations

from open_context.eval.runner import CaseResult, EvalReport

_HEADERS = ("case", "kind", "user", "rank", "answer", "stale", "hidden", "violations", "result")


def _mark(value: bool | None) -> str:
    return "-" if value is None else ("yes" if value else "NO")


def _row(r: CaseResult) -> tuple[str, ...]:
    outcome = f"ERROR {r.error}" if r.error else "pass" if r.passed else "FAIL"
    rank = "-" if r.case.expect is None else (str(r.rank) if r.rank else f">{r.k}")
    return (
        r.case.id,
        r.case.kind,
        r.case.user,
        rank,
        _mark(r.answer_found),
        _mark(r.stale_ok),
        "-" if r.hidden_count is None else str(r.hidden_count),
        str(len(r.violations)),
        outcome,
    )


def _pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.1f}%)" if d else "n/a"


def format_report(report: EvalReport, k: int) -> str:
    """The per-case table, violation details and a summary block."""
    rows = [_HEADERS, *(_row(r) for r in report.results)]
    widths = [max(len(row[i]) for row in rows) for i in range(len(_HEADERS))]

    def line(cells: tuple[str, ...]) -> str:
        return "  ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True)).rstrip()

    out = [line(rows[0]), "  ".join("-" * w for w in widths)]
    out += [line(r) for r in rows[1:]]

    details = [f"  {r.case.id} ({r.case.user}): {v}" for r in report.results for v in r.violations]
    if details:
        out += ["", "PERMISSION VIOLATIONS:", *details]

    hit, n = report.hits
    ans, n_ans = report.answers
    st, n_st = report.staleness
    pc, n_pc = report.permission_cases
    passed = sum(r.passed for r in report.results)
    out += [
        "",
        f"Cases passed:                {_pct(passed, len(report.results))}",
        f"Retrieval hit rate (hit@{k}):  {_pct(hit, n)}",
        f"Answer found (answer@{k}):     {_pct(ans, n_ans)}",
        f"MRR:                         {report.mrr:.3f}",
        f"Staleness flags correct:     {_pct(st, n_st)}",
        f"Permission cases passed:     {_pct(pc, n_pc)}",
        f"Permission violations:       {report.violations}   (must be 0)",
    ]
    if report.errors:
        out.append(f"Errors:                      {report.errors}")
    return "\n".join(out)

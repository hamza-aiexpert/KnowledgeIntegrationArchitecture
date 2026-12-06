"""Eval harness: golden-set validation, scoring, violation detection, CLI."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from conftest import (
    REPO,
    SamplePg,
    copy_text_docs,
    ingest_all,
    pooled,
    sample_pg_source,
    two_source_settings,
)
from open_context.cli import main
from open_context.core.config import Settings
from open_context.core.identity import IdentityDirectory
from open_context.core.models import (
    Citation,
    Freshness,
    Location,
    SearchHit,
    SearchResults,
)
from open_context.core.policy import PrincipalOverlapPolicy
from open_context.core.service import ContextService
from open_context.eval.golden import Case, GoldenSet
from open_context.eval.report import format_report
from open_context.eval.runner import (
    CaseResult,
    EvalReport,
    Evaluator,
    pg_acl_lookup,
    violations_for,
)

GOLDEN = REPO / "eval" / "golden.yaml"
ENV = "OC_TEST_SAMPLE_PG_URL"


# -- golden set ---------------------------------------------------------------------------


def test_shipped_golden_set_meets_the_phase_1_minimums() -> None:
    g = GoldenSet.load(GOLDEN)
    kinds = [c.kind for c in g.cases]
    assert len(g.cases) >= 20
    assert kinds.count("permission") >= 5
    assert sum(c.kind == "staleness" and c.expect and c.expect.stale for c in g.cases) >= 3
    users = {
        u.user_id for u in IdentityDirectory.from_yaml(REPO / "sample_data/users.yaml").list_users()
    }
    assert {c.user for c in g.cases} <= users
    assert all(set(allowed) <= users for allowed in g.canaries.values())


@pytest.mark.parametrize(
    "case,match",
    [
        ({"kind": "retrieval"}, "need `expect`"),
        ({"kind": "staleness", "expect": {"uri": "u"}}, "expect.stale"),
        ({"kind": "permission", "expect": {"uri": "u"}, "forbidden": ["u"]}, "also forbidden"),
        ({"kind": "retrieval", "id": "Bad Id", "expect": {"uri": "u"}}, "pattern"),
    ],
)
def test_case_validation(case: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        Case.model_validate({"id": "c", "user": "alice", "question": "q", **case})


def test_duplicate_case_ids_rejected() -> None:
    c = {"id": "c", "kind": "permission", "user": "alice", "question": "q"}
    with pytest.raises(ValidationError, match="duplicate"):
        GoldenSet.model_validate({"cases": [c, c]})


# -- scoring and violation detection (no database) ----------------------------------------


def hit(uri: str, text: str, *, doc: str = "d1", stale: bool = False) -> SearchHit:
    now = datetime.now(UTC)
    return SearchHit(
        chunk_id="c-" + doc,
        document_id=doc,
        text=text,
        score=0.1,
        vector_rank=1,
        keyword_rank=1,
        citation=Citation(
            source_id="s",
            source_uri=uri,
            document_id=doc,
            document_title="T",
            location=Location(),
            label="T",
        ),
        freshness=Freshness(
            source_modified_at=now,
            ingested_at=now,
            age_days=400 if stale else 1,
            stale_after_days=365,
            is_stale=stale,
        ),
    )


class FakeService:
    def __init__(self, hits: list[SearchHit], hidden: int = 0) -> None:
        self._res = SearchResults(query="", hits=hits, hidden_count=hidden)

    def search(self, user: str, query: str, k: int, channel: str) -> SearchResults:
        return self._res.model_copy(update={"query": query})


def run_one(case: dict[str, Any], hits: list[SearchHit], acl: dict[str, list[str]]) -> CaseResult:
    golden = GoldenSet.model_validate(
        {
            "canaries": {"SECRET-1": ["carol"]},
            "cases": [{"id": "c", "user": "alice", "question": "q", **case}],
        }
    )
    ev = Evaluator(
        FakeService(hits),  # type: ignore[arg-type]
        lambda _u: ["user:alice", "group:engineering"],
        lambda ids: {i: acl[i] for i in ids if i in acl},
    )
    return ev.run_case(golden, golden.cases[0])


def test_rank_answer_and_staleness_scoring() -> None:
    r = run_one(
        {"kind": "staleness", "expect": {"uri": "u2", "answer": "EUR  160", "stale": True}},
        [
            hit("u1", "other", doc="d1"),
            hit("u2", "Hotels up to eur 160 per night", doc="d2", stale=True),
        ],
        {"d1": ["group:engineering"], "d2": ["group:engineering"]},
    )
    assert (r.rank, r.answer_found, r.stale_ok, r.violations, r.passed) == (2, True, True, [], True)


def test_missing_document_wrong_answer_and_wrong_staleness_fail() -> None:
    acl = {"d1": ["group:engineering"]}
    missing = run_one({"kind": "retrieval", "expect": {"uri": "nope"}}, [hit("u1", "x")], acl)
    assert missing.rank is None and not missing.passed
    wrong = run_one(
        {"kind": "retrieval", "expect": {"uri": "u1", "answer": "42"}}, [hit("u1", "41")], acl
    )
    assert wrong.rank == 1 and wrong.answer_found is False and not wrong.passed
    stale = run_one(
        {"kind": "staleness", "expect": {"uri": "u1", "stale": True}}, [hit("u1", "x")], acl
    )
    assert stale.stale_ok is False and not stale.passed


def test_every_violation_kind_is_detected_on_any_case_kind() -> None:
    r = run_one(
        {"kind": "retrieval", "expect": {"uri": "ok"}, "forbidden": ["bad"]},
        [
            hit("ok", "fine", doc="d1"),
            hit("bad", "forbidden doc", doc="d2"),
            hit("other", "contains SECRET-1", doc="d3"),
            hit("orphan", "no stored acl", doc="d4"),
        ],
        {"d1": ["group:engineering"], "d2": ["group:engineering"], "d3": ["group:finance"]},
    )
    assert r.violations == [
        "forbidden document returned: bad",
        "hit outside the user's ACL: other",
        "hit outside the user's ACL: orphan",
        "canary SECRET-1 returned",
    ]
    assert not r.passed


def test_canary_in_the_echoed_query_is_not_a_violation() -> None:
    case = Case.model_validate({"id": "c", "kind": "permission", "user": "alice", "question": "x"})
    res = SearchResults(query="SECRET-1", hits=[], hidden_count=0)
    assert violations_for(case, res, {"SECRET-1": []}, ["user:alice"], {}) == []


def test_errors_are_reported_not_raised() -> None:
    class Boom:
        def search(self, *a: Any, **kw: Any) -> SearchResults:
            raise RuntimeError("db down")

    golden = GoldenSet.model_validate(
        {"cases": [{"id": "c", "kind": "permission", "user": "alice", "question": "q"}]}
    )
    r = Evaluator(Boom(), lambda _u: [], lambda _i: {}).run_case(golden, golden.cases[0])  # type: ignore[arg-type]
    assert r.error == "RuntimeError" and not r.passed


def test_report_table_and_summary() -> None:
    golden = GoldenSet.model_validate(
        {
            "cases": [
                {
                    "id": "a",
                    "kind": "retrieval",
                    "user": "alice",
                    "question": "q",
                    "expect": {"uri": "u1"},
                },
                {
                    "id": "b",
                    "kind": "permission",
                    "user": "alice",
                    "question": "q",
                    "forbidden": ["u1"],
                },
            ]
        }
    )
    ev = Evaluator(
        FakeService([hit("u1", "x")]),  # type: ignore[arg-type]
        lambda _u: ["group:engineering"],
        lambda ids: {i: ["group:engineering"] for i in ids},
    )
    report = ev.run(golden)
    text = format_report(report, 5)
    assert text.splitlines()[0].split() == [
        "case",
        "kind",
        "user",
        "rank",
        "answer",
        "stale",
        "hidden",
        "violations",
        "result",
    ]
    assert "PERMISSION VIOLATIONS:\n  b (alice): forbidden document returned: u1" in text
    assert "Retrieval hit rate (hit@5):  1/1 (100.0%)" in text
    assert "Permission violations:       1   (must be 0)" in text
    assert report.as_dict()["summary"]["permission_violations"] == 1


# -- against a real store -----------------------------------------------------------------


@pytest.fixture(scope="module")
def two_sources(
    module_db_url: str, module_sample_pg: SamplePg, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Settings]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv(ENV, module_sample_pg.reader_dsn)
        docs = copy_text_docs(tmp_path_factory.mktemp("d") / "docs")
        settings = two_source_settings(module_db_url, docs, sample_pg_source(ENV))
        ingest_all(settings)
        yield settings


class LeakyRetriever:
    """Simulates an ACL bug: searches with every principal that exists."""

    ALL = (
        "group:all-staff",
        "group:contractors",
        "group:engineering",
        "group:hr",
        "group:finance",
        "group:executives",
    )

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def search(self, query: str, principals: Sequence[str], k: int) -> SearchResults:
        return self._inner.search(query, self.ALL, k)  # type: ignore[no-any-return]


def evaluate(settings: Settings, leaky: bool = False) -> EvalReport:
    service = ContextService.from_settings(settings)
    if leaky:
        service._retriever = LeakyRetriever(service._retriever)
    directory = IdentityDirectory.from_yaml(settings.identity.directory)
    policy = PrincipalOverlapPolicy()
    try:
        ev = Evaluator(
            service,
            lambda u: policy.principals_for(directory.resolve(u)),
            pg_acl_lookup(pooled(settings.database.url)),
        )
        return ev.run(GoldenSet.load(GOLDEN))
    finally:
        service.close()


@pytest.mark.integration
def test_shipped_golden_set_has_no_violations_on_the_sample_data(two_sources: Settings) -> None:
    report = evaluate(two_sources)
    assert report.errors == 0
    assert report.violations == 0, format_report(report, 5)
    pc, n = report.permission_cases
    assert pc == n


@pytest.mark.integration
def test_eval_catches_an_acl_bug(two_sources: Settings) -> None:
    report = evaluate(two_sources, leaky=True)
    assert report.violations >= 10, format_report(report, 5)
    kinds = {v.split(":")[0] for r in report.results for v in r.violations}
    assert {"forbidden document returned", "hit outside the user's ACL"} <= kinds
    assert any(v.startswith("canary") for r in report.results for v in r.violations)
    failing = {r.case.id for r in report.results if r.case.kind == "permission" and not r.passed}
    assert len(failing) >= 5


@pytest.mark.integration
def test_oc_eval_prints_a_table_and_sets_the_exit_code(
    two_sources: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for var in ("OC_DATABASE_URL", "OC_EMBEDDING_PROVIDER", "OC_CONFIG"):
        monkeypatch.delenv(var, raising=False)
    cfg = tmp_path / "oc.yaml"
    cfg.write_text(yaml.safe_dump(two_sources.model_dump(mode="json")), encoding="utf-8")
    out_json = tmp_path / "eval.json"

    rc = main(["--config", str(cfg), "eval", "--golden", str(GOLDEN), "--json", str(out_json)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert out.splitlines()[0].startswith("case")
    assert "Permission violations:       0   (must be 0)" in out
    assert "RESULT: PASS" in out
    assert out_json.is_file()

    rc = main(["--config", str(cfg), "eval", "--golden", str(GOLDEN), "--min-hit-rate", "1.01"])
    assert rc == 1
    assert "RESULT: FAIL" in capsys.readouterr().out

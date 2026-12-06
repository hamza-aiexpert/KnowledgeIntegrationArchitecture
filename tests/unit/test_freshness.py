from datetime import UTC, datetime, timedelta

from open_context.core.models import Location
from open_context.core.retrieval.hybrid import citation_label, freshness_for

NOW = datetime(2026, 12, 6, tzinfo=UTC)


def test_freshness_threshold_is_exclusive() -> None:
    at = freshness_for(NOW - timedelta(days=365), NOW, 365, NOW)
    over = freshness_for(NOW - timedelta(days=366), NOW, 365, NOW)
    assert (at.age_days, at.is_stale) == (365, False)
    assert (over.age_days, over.is_stale) == (366, True)


def test_future_modified_time_is_age_zero() -> None:
    assert freshness_for(NOW + timedelta(days=2), NOW, 30, NOW).age_days == 0


def test_citation_label() -> None:
    assert citation_label("Doc", Location()) == "Doc"
    assert citation_label("Doc", Location(page=3)) == "Doc, p. 3"
    # top heading equal to the title is not repeated
    assert citation_label(
        "Leave Policy", Location(heading_path=("Leave Policy", "Sick leave"))
    ) == ("Leave Policy, Sick leave")
    assert citation_label("Leave Policy", Location(heading_path=("Leave Policy",))) == (
        "Leave Policy"
    )

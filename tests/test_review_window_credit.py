"""Review credit belongs to the reviewer on the day of submission."""

from datetime import datetime, timezone

from ascend.integrations.github_window import GithubRead, _take_pulls
from ascend.sync_windows import Window


def instant(day: int) -> datetime:
    return datetime(2026, 4, day, 13, 25, 42, tzinfo=timezone.utc)


def review(login, state, day=None):
    row = {"author": {"login": login}, "state": state}
    if day is not None:
        row["submittedAt"] = instant(day).isoformat()
    return row


def pull(number, reviews, *, merged=False, updated=True):
    row = {
        "number": number,
        "author": {"login": "writer"},
        "state": "MERGED" if merged else "OPEN",
        "createdAt": instant(1).isoformat(),
        "latestReviews": reviews,
    }
    if updated:
        row["updatedAt"] = instant(6).isoformat()
    if merged:
        row["mergedAt"] = instant(5).isoformat()
    return row


def credits(merged, opened):
    read = GithubRead(window=Window(since=instant(1), until=instant(7)))
    _take_pulls(read, merged, opened, "sample", {"writer", "fern", "ash", "elm"})
    return sorted((event["reviewer"], event["at"]) for event in read.reviews)


def test_only_teammates_receive_one_credit_per_review_at_submission():
    pr = pull(1, [
        review("writer", "COMMENTED", 2),
        review("fern", "APPROVED", 2),
        review("ash", "CHANGES_REQUESTED", 3),
        review("elm", "COMMENTED", 4),
    ], merged=True)

    assert credits([pr], []) == [
        ("ash", instant(3)),
        ("elm", instant(4)),
        ("fern", instant(2)),
    ]


def test_missing_submission_uses_merge_or_open_update_then_creation():
    merged = pull(1, [review("ash", "APPROVED")], merged=True)
    opened = pull(2, [review("elm", "COMMENTED")])
    untouched = pull(3, [review("fern", "CHANGES_REQUESTED")], updated=False)

    assert credits([merged], [opened, untouched]) == [
        ("ash", instant(5)),
        ("elm", instant(6)),
        ("fern", instant(1)),
    ]

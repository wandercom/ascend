"""A reviewer's home repository is determined over the whole stored day."""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from ascend.db import get_connection, init_db
from ascend.integrations.github_metrics import slice_metrics
from ascend.integrations.github_window import GithubRead
from ascend.integrations.window_snapshot import store_window
from ascend.snapshot_days import all_days, member_days, merge_metrics
from ascend.sync_windows import Window
from tests.test_daily_snapshot_ratios import database, insert
from tests.test_report_team_dst import _rows

from .sync_watermark_support import DAY, HOUR

MIDNIGHT = datetime(2026, 8, 4, tzinfo=UTC)
DATE = MIDNIGHT.date().isoformat()
SPLIT = ((0, 12), (12, 24))


def _reviews(reviewer: str, repo: str, *hours: int) -> list[dict]:
    return [
        {"reviewer": reviewer, "repo": repo, "at": MIDNIGHT + hour * HOUR}
        for hour in hours
    ]


def _counts(metrics: dict) -> tuple[int, int]:
    return metrics["reviews_given"], metrics["reviews_cross_repo"]


def _history(
    path: Path, reviews: list[dict], windows: tuple[tuple[int, int], ...] = SPLIT,
) -> dict[str, tuple[int, int]]:
    handles = sorted({review["reviewer"] for review in reviews})
    by_id = dict(enumerate(handles, 1))
    members = [
        {"id": member_id, "name": handle, "github": handle}
        for member_id, handle in by_id.items()
    ]
    with closing(init_db(path)) as conn:
        conn.executemany(
            "INSERT INTO members (id, name, github) VALUES (:id, :name, :github)", members,
        )
        conn.commit()
        stored = []
        for start, end in windows:
            window = Window(since=MIDNIGHT + start * HOUR, until=MIDNIGHT + end * HOUR)
            read = GithubRead(
                window=window, handles=handles,
                reviews=[r for r in reviews if window.contains(r["at"])],
            )
            store_window(conn, members, window, window.until, UTC, 24, read, None)
            conn.commit()
            after = _rows(conn)
            assert after[:len(stored)] == stored
            assert len(after) == len(stored) + len(members)
            stored = after

    with closing(get_connection(path)) as conn:
        days = all_days(conn, DATE, DATE)
        assert _rows(conn) == stored
    assert len(days) == len(members)
    return {by_id[row["member_id"]]: _counts(row["metrics"]) for row in days}


def test_split_matches_full_day(tmp_path: Path) -> None:
    reviews = _reviews("fern", "pond", 9) + _reviews("fern", "ridge", 14)
    whole = _history(tmp_path / "whole.db", reviews, ((0, 24),))
    assert whole == {"fern": (2, 1)}
    assert _history(tmp_path / "split.db", reviews) == whole


def test_afternoon_changes_home_repository(tmp_path: Path) -> None:
    reviews = _reviews("fern", "pond", 8, 9, 10) + _reviews("fern", "ridge", 11, 13, 14, 15, 16)
    assert _history(tmp_path / "daily.db", reviews) == {"fern": (8, 3)}


def test_three_repositories_tied_across_three_slices(tmp_path: Path) -> None:
    reviews = [
        *_reviews("fern", "pond", 6, 7),
        *_reviews("fern", "ridge", 10, 11),
        *_reviews("fern", "grove", 17, 18),
    ]
    windows = ((0, 8), (8, 16), (16, 24))
    assert _history(tmp_path / "daily.db", reviews, windows) == {"fern": (6, 4)}


def test_morning_backfilled_after_afternoon(tmp_path: Path) -> None:
    reviews = _reviews("fern", "pond", 9, 10) + _reviews("fern", "ridge", 13, 14, 15)
    # Backfill requests the full day, leaving only the morning uncovered.
    windows = ((12, 24), (0, 24))
    assert _history(tmp_path / "daily.db", reviews, windows) == {"fern": (5, 2)}


def test_each_reviewer_has_their_own_home(tmp_path: Path) -> None:
    reviews = [
        *_reviews("fern", "pond", 9, 10),
        *_reviews("fern", "ridge", 14),
        *_reviews("moss", "pond", 11),
        *_reviews("moss", "ridge", 13, 14, 15),
    ]
    assert _history(tmp_path / "daily.db", reviews) == {"fern": (3, 1), "moss": (4, 1)}


def test_same_repository_in_both_slices(tmp_path: Path) -> None:
    reviews = _reviews("fern", "pond", 9, 14)
    assert _history(tmp_path / "daily.db", reviews) == {"fern": (2, 0)}


def test_daily_home_can_be_second_in_both_slices(tmp_path: Path) -> None:
    reviews = [
        *_reviews("fern", "pond", 7, 8, 9),
        *_reviews("fern", "ridge", 10, 11, 13, 14),
        *_reviews("fern", "grove", 15, 16, 17),
    ]
    assert _history(tmp_path / "daily.db", reviews) == {"fern": (10, 6)}


def test_historical_rows_without_repository_counts(tmp_path: Path) -> None:
    path = tmp_path / "daily.db"
    database(path)
    with closing(get_connection(path)) as conn:
        insert(conn, 1, DATE, {"reviews_given": 3, "reviews_cross_repo": 1})
        insert(conn, 1, DATE, {"reviews_given": 5, "reviews_cross_repo": 2})
        conn.commit()
        before = _rows(conn)
        day, = member_days(conn, 1, DATE, DATE)
        assert _counts(day["metrics"]) == (8, 3)
        assert _rows(conn) == before


def test_historical_reach_survives_a_new_slice() -> None:
    historical = {"reviews_given": 5, "reviews_cross_repo": 2}
    afternoon = Window(since=MIDNIGHT + 12 * HOUR, until=MIDNIGHT + DAY)
    reviews = _reviews("fern", "pond", 13, 14) + _reviews("fern", "ridge", 15)
    read = GithubRead(window=afternoon, handles=["fern"], reviews=reviews)
    current = slice_metrics(read, afternoon)["fern"]
    assert _counts(merge_metrics([historical, current])) == (8, 3)

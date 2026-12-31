"""GitHub credit follows the whole commit ID even when displayed hashes coincide."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.integrations import git_history, github
from ascend.integrations.github_metrics import member_activity, slice_metrics
from ascend.integrations.github_window import GithubRead, read_github
from ascend.sync_windows import Window

from .sync_watermark_support import DAY, HOUR

MIDNIGHT = datetime(2026, 8, 4, tzinfo=UTC)
TODAY = Window(since=MIDNIGHT, until=MIDNIGHT + DAY)
NOON = MIDNIGHT + 12 * HOUR
TRAILER = "Co-authored-by: Moss <moss@example.invalid>\n"
MEMBERS = [{"github": "fern"}, {"github": "moss"}]


def record(sha: str, at: datetime, message: str, added: int, body: str) -> dict:
    return {
        "hash": sha,
        "author_name": "Fern",
        "author_email": "fern@example.invalid",
        "message": message,
        "date": at.isoformat(),
        "ts": int(at.timestamp()),
        "body": body,
        "files": [("src/pond.py", added, 0)],
    }


def history(first_at: datetime = NOON) -> list[dict]:
    # Git records author time to the second, so it can match on distinct commits.
    return [
        record("abcd1234" + "1" * 32, first_at, "Plant reeds", 3, TRAILER * 2),
        record("abcd1234" + "2" * 32, NOON, "Add lilies", 7, TRAILER),
    ]


def collect(tmp_path: Path, **histories: list[dict]) -> GithubRead:
    for repo in histories:
        (tmp_path / repo / ".git").mkdir(parents=True)

    def read_history(repo: Path, *_: object) -> git_history.HistoryRead:
        return git_history.HistoryRead(repo=repo.name, records=histories[repo.name])

    with (
        patch.object(github, "_run_cmd", return_value=("[]", "", 0)),
        patch.object(git_history, "read_history", read_history),
    ):
        read = read_github(MEMBERS, str(tmp_path), "sample", TODAY, TODAY.until, workers=1)
    assert read.status == "complete", read.reason
    return read


@pytest.fixture
def pond(tmp_path: Path) -> GithubRead:
    return collect(tmp_path, pond=history())


def test_distinct_commits_with_the_same_prefix(pond: GithubRead) -> None:
    assert slice_metrics(pond, TODAY)["fern"]["commits_count"] == 2


def test_display_keeps_both_abbreviated_hashes(pond: GithubRead) -> None:
    commits = member_activity(pond, TODAY)["fern"]["commits"]
    assert [c["hash"] for c in commits] == ["abcd1234", "abcd1234"]


def test_production_lines_include_both_commits(pond: GithubRead) -> None:
    assert slice_metrics(pond, TODAY)["fern"]["prod_lines_added"] == 10


def test_coauthor_receives_credit_for_both_commits(pond: GithubRead) -> None:
    assert slice_metrics(pond, TODAY)["moss"]["coauthored_commits"] == 2


def test_repeated_trailer_counts_once(tmp_path: Path) -> None:
    first, _ = history()
    read = collect(tmp_path, pond=[first])
    assert slice_metrics(read, TODAY)["moss"]["coauthored_commits"] == 1


@pytest.mark.parametrize("handle,metric", [
    ("fern", "commits_count"),
    ("moss", "coauthored_commits"),
])
def test_distinct_ids_with_matching_log_fields(tmp_path: Path, handle: str, metric: str) -> None:
    # A rebase can change the parent while preserving every other field in this log.
    first, second = history()
    rebased = {**first, "hash": second["hash"]}
    read = collect(tmp_path, pond=[first, rebased])
    assert slice_metrics(read, TODAY)[handle][metric] == 2


@pytest.fixture
def mirrored(tmp_path: Path) -> GithubRead:
    first, second = history()
    return collect(tmp_path, pond=[first], ridge=[first.copy(), second])


def test_repository_copy_adds_no_author_credit(mirrored: GithubRead) -> None:
    fern = member_activity(mirrored, TODAY)["fern"]
    assert fern["commits_count"] == 2
    assert fern["prod_lines_added"] == 10
    assert sorted((c["repo"], c["message"]) for c in fern["commits"]) == [
        ("pond", "Plant reeds"),
        ("ridge", "Add lilies"),
    ]


def test_repository_copy_adds_no_coauthor_credit(mirrored: GithubRead) -> None:
    assert slice_metrics(mirrored, TODAY)["moss"]["coauthored_commits"] == 2


@pytest.fixture
def with_context(tmp_path: Path) -> GithubRead:
    return collect(tmp_path, pond=history(first_at=NOON - DAY))


def test_older_context_does_not_hide_todays_commit(with_context: GithubRead) -> None:
    fern = member_activity(with_context, TODAY)["fern"]
    assert [c["message"] for c in fern["commits"]] == ["Add lilies"]
    assert fern["commits_count"] == 1
    assert fern["prod_lines_added"] == 7


def test_older_context_does_not_hide_todays_coauthor_credit(with_context: GithubRead) -> None:
    activity = member_activity(with_context, TODAY)
    assert activity["moss"]["coauthored_commits"] == 1

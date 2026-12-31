"""Aggregate GitHub credit follows the full commit ID across repositories."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.integrations import github

from .sync_watermark_support import HOUR, START

MEMBERS = [{"github": "fern"}, {"github": "moss"}]
TRAILER = "Co-authored-by: Moss <moss@example.invalid>\n"


def record(
    sha: str, message: str, added: int, path: str = "src/pond.py", body: str = TRAILER,
) -> str:
    at = START + HOUR
    return "\x1e" + "\x1f".join([
        sha, "Fern", "fern@example.invalid", message, at.isoformat(),
        str(int(at.timestamp())), f"{body}\n{added}\t0\t{path}\n",
    ])


COMMIT_A = record("abcd1234" + "1" * 32, "Plant reeds", 3)
COMMIT_B = record("abcd1234" + "2" * 32, "Add lilies", 7)


@contextmanager
def git_logs(tmp_path: Path, **histories: str) -> Iterator[None]:
    for repo in histories:
        (tmp_path / repo / ".git").mkdir(parents=True)

    def read_log(cmd: list[str], **kwargs: object) -> tuple[str, str, int]:
        assert cmd[3] == "log"
        return histories[Path(cmd[2]).name], "", 0

    empty_prs = {"error": None, "open": [], "merged": [], "coverage_complete": True}
    with (
        patch.object(github, "_run_cmd", read_log),
        patch.object(github, "fetch_prs", return_value=empty_prs),
    ):
        yield


def collect(tmp_path: Path, **histories: str) -> dict:
    with git_logs(tmp_path, **histories):
        return github.fetch_all_github(MEMBERS, str(tmp_path), "sample", START, skip_fetch=True)


@pytest.fixture
def pond(tmp_path: Path) -> dict:
    return collect(tmp_path, pond=COMMIT_A + COMMIT_B)


def test_distinct_commits_with_the_same_prefix(pond: dict) -> None:
    assert sorted(c["message"] for c in pond["fern"]["commits"]) == ["Add lilies", "Plant reeds"]


def test_display_keeps_both_abbreviated_hashes(pond: dict) -> None:
    assert [c["hash"] for c in pond["fern"]["commits"]] == ["abcd1234", "abcd1234"]


def test_production_lines_include_both_commits(pond: dict) -> None:
    assert pond["fern"]["lines"]["prod_added"] == 10


def test_coauthor_receives_credit_for_both_commits(pond: dict) -> None:
    assert pond["moss"]["coauthored_commits"] == 2


@pytest.fixture
def mirrored(tmp_path: Path) -> dict:
    return collect(tmp_path, pond=COMMIT_A, ridge=COMMIT_A + COMMIT_B)


def test_first_repository_keeps_the_shared_commit(mirrored: dict) -> None:
    commits = mirrored["fern"]["commits"]
    assert sorted((c["repo"], c["message"]) for c in commits) == [
        ("pond", "Plant reeds"),
        ("ridge", "Add lilies"),
    ]


def test_repository_copy_adds_no_production_lines(mirrored: dict) -> None:
    assert mirrored["fern"]["lines"]["prod_added"] == 10


def test_repository_copy_adds_no_coauthor_credit(mirrored: dict) -> None:
    assert mirrored["moss"]["coauthored_commits"] == 2


@pytest.fixture
def rebased(tmp_path: Path) -> dict:
    # A different parent can change the ID while all other log fields match.
    body = TRAILER * 2 + "Co-authored-by: Fern <fern@example.invalid>\n"
    history = "".join(
        record("a" * 39 + digit, "Plant reeds", 4, "src/reed.py", body)
        for digit in ("1", "2")
    )
    return collect(tmp_path, pond=history)


def test_ids_differing_only_in_the_last_digit_count_separately(rebased: dict) -> None:
    assert len(rebased["fern"]["commits"]) == 2


def test_matching_changes_both_add_production_lines(rebased: dict) -> None:
    assert rebased["fern"]["lines"]["prod_added"] == 8


def test_repeated_trailers_count_once_per_commit(rebased: dict) -> None:
    assert rebased["moss"]["coauthored_commits"] == 2


def test_author_receives_no_coauthor_credit(rebased: dict) -> None:
    assert rebased["fern"]["coauthored_commits"] == 0


@pytest.fixture
def member(tmp_path: Path) -> dict:
    with git_logs(tmp_path, pond=COMMIT_A + COMMIT_B):
        return github.fetch_member_github("fern", str(tmp_path), "sample", START, skip_fetch=True)


def test_member_receives_both_commits(member: dict) -> None:
    assert len(member["commits"]) == 2


def test_member_receives_both_production_line_counts(member: dict) -> None:
    assert member["lines"]["prod_added"] == 10

"""Partial-clone prefetch for checkouts with a Git directory pointer."""

from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import pytest

from ascend.integrations import git_prefetch

from .sync_watermark_support import START

SINCE = START.strftime("%Y-%m-%dT%H:%M:%S")
LOCAL = "f" * 40


def checkout(tmp_path: Path, git_dir: str | Path) -> Path:
    repo = tmp_path / "reed"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {git_dir}\n")
    return repo


def promisor(git_dir: Path) -> None:
    pack = git_dir / "objects" / "pack"
    pack.mkdir(parents=True)
    (pack / f"pack-{'a' * 40}.promisor").touch()


def worktree(tmp_path: Path, git_dir: Path, common: str | Path) -> Path:
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text(f"{common}\n")
    return checkout(tmp_path, git_dir)


@pytest.fixture
def linked(tmp_path: Path) -> Path:
    common = tmp_path / "vault" / "main.git"
    promisor(common)
    return worktree(tmp_path, common / "worktrees" / "reed", "../..")


@pytest.fixture
def many_blobs() -> list[str]:
    return [f"{i:040x}" for i in range(1, 2002)]


class RecordingGit:
    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        self.batches: list[list[str]] = []
        self.fetch_error: OSError | ValueError | None = None
        self.fetch_status = 0

    def __call__(self, args: list[str], text_in: str | None) -> tuple[str, str, int]:
        if args[0] == "config":
            return "remote.pond.promisor true\n", "", 0
        if args[0] == "log":
            assert "--raw" in args
            assert f"--since={SINCE}" in args
            # Successive edits, newest first. Only the checked-out version is local.
            out = "".join(
                f":100644 100644 {old} {new} M\treed.py\n"
                for new, old in pairwise([LOCAL, *self.missing])
            )
            return out, "", 0
        if "cat-file" in args:
            assert "--no-lazy-fetch" in args
            assert text_in is not None
            out = "".join(
                f"{oid}\n" if oid == LOCAL else f"{oid} missing\n"
                for oid in text_in.splitlines()
            )
            return out, "", 0
        if "fetch" in args:
            assert "pond" in args
            assert "--stdin" in args
            assert text_in is not None
            self.batches.append(text_in.splitlines())
            if self.fetch_error is not None:
                raise self.fetch_error
            return "", "", self.fetch_status
        pytest.fail(f"unexpected git arguments: {args}")


def test_relative_gitdir_marks_checkout_partial(tmp_path: Path) -> None:
    repo = checkout(tmp_path, "../vault/reed.git")
    promisor(tmp_path / "vault" / "reed.git")
    assert git_prefetch.is_partial(repo)


def test_absolute_gitdir_with_space_fetches_only_missing_blob(tmp_path: Path) -> None:
    git_dir = tmp_path / "git vault" / "reed.git"
    repo = checkout(tmp_path, git_dir)
    promisor(git_dir)
    missing = "b" * 40
    git = RecordingGit([missing])
    git_prefetch.prefetch(repo, SINCE, git)
    assert git.batches == [[missing]]


def test_relative_commondir_fetches_both_blobs_together(linked: Path) -> None:
    missing = ["b" * 40, "c" * 40]
    git = RecordingGit(missing)
    assert git_prefetch.is_partial(linked)
    git_prefetch.prefetch(linked, SINCE, git)
    assert len(git.batches) == 1
    assert sorted(git.batches[0]) == missing


def test_absolute_commondir_splits_2001_blobs(tmp_path: Path, many_blobs: list[str]) -> None:
    common = tmp_path / "vault" / "shared.git"
    promisor(common)
    repo = worktree(tmp_path, tmp_path / "admin" / "reed", common)
    git = RecordingGit(many_blobs)
    git_prefetch.prefetch(repo, SINCE, git)
    assert [len(batch) for batch in git.batches] == [2000, 1]
    first, last = git.batches
    assert sorted(first + last) == many_blobs


def test_linked_timeout_stops_after_first_batch(linked: Path, many_blobs: list[str]) -> None:
    git = RecordingGit(many_blobs)
    timeout = TimeoutError("time limit hit")
    git.fetch_error = timeout
    with pytest.raises(TimeoutError) as caught:
        git_prefetch.prefetch(linked, SINCE, git)
    assert caught.value is timeout
    assert [len(batch) for batch in git.batches] == [2000]


def test_refused_batch_stops_prefetch(linked: Path, many_blobs: list[str]) -> None:
    git = RecordingGit(many_blobs)
    git.fetch_status = 1
    git_prefetch.prefetch(linked, SINCE, git)
    assert [len(batch) for batch in git.batches] == [2000]


@pytest.mark.parametrize("error", [
    FileNotFoundError("git"),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
])
def test_fetch_error_falls_back(
    linked: Path, many_blobs: list[str], error: OSError | ValueError,
) -> None:
    git = RecordingGit(many_blobs)
    git.fetch_error = error
    git_prefetch.prefetch(linked, SINCE, git)
    assert [len(batch) for batch in git.batches] == [2000]


def test_linked_without_promisor_skips_prefetch(tmp_path: Path) -> None:
    common = tmp_path / "vault" / "main.git"
    pack = common / "objects" / "pack"
    pack.mkdir(parents=True)
    (pack / f"pack-{'a' * 40}.pack").touch()
    repo = worktree(tmp_path, common / "worktrees" / "reed", "../..")
    git = Mock()
    assert not git_prefetch.is_partial(repo)
    git_prefetch.prefetch(repo, SINCE, git)
    git.assert_not_called()

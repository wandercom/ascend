"""Partial-clone prefetch for checkouts with a Git directory pointer."""

from itertools import pairwise
from pathlib import Path
from threading import Event, Thread, current_thread
from typing import IO
from unittest.mock import Mock, patch

import pytest

from ascend.integrations import git_history, git_prefetch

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


@pytest.mark.parametrize("common", [b"\n", b"\r\n", b"\r", b"\n\n", b".\n"])
def test_local_commondir_keeps_batched_fetch(tmp_path: Path, common: bytes) -> None:
    repo = tmp_path / "reed"
    git_dir = repo / ".git"
    promisor(git_dir)
    (git_dir / "commondir").write_bytes(common)
    missing = ["b" * 40, "c" * 40]
    git = RecordingGit(missing)
    git_prefetch.prefetch(repo, SINCE, git)
    assert git.batches == [missing]


def test_newline_commondir_is_relative_to_pointed_git_directory(tmp_path: Path) -> None:
    git_dir = tmp_path / "vault" / "reed.git"
    repo = worktree(tmp_path, git_dir, "")
    promisor(git_dir)
    assert git_prefetch.is_partial(repo)


class ControlledProbe(Thread):
    """Let the caller proceed at a simulated stall or when the probe finishes."""

    def start(self) -> None:
        self.ready = Mock(wraps=Event())
        # Reserve the real join for cleanup after the pointer is released.
        self.finish = Mock(wraps=super().join)
        super().start()

    def run(self) -> None:
        try:
            super().run()
        finally:
            # Also wake the caller if the probe never opens the expected file.
            self.ready.set()

    def join(self, timeout: float | None = None) -> None:
        self.ready.wait()


@pytest.fixture(autouse=True)
def control_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wait for the actual result unless the test explicitly stalls a lookup."""
    if hasattr(git_prefetch, "Thread"):
        monkeypatch.setattr(git_prefetch, "Thread", ControlledProbe)


@pytest.mark.parametrize("partial", [False, True])
def test_relative_gitdir_during_delayed_open(tmp_path: Path, partial: bool) -> None:
    repo = checkout(tmp_path, "../vault/reed.git")
    git_dir = tmp_path / "vault" / "reed.git"
    if partial:
        promisor(git_dir)
    else:
        (git_dir / "objects" / "pack").mkdir(parents=True)

    release = Event()
    pending: list[ControlledProbe] = []
    original = Path.open

    def delayed_open(path: Path, mode: str) -> IO[bytes]:
        worker = current_thread()
        if path == repo / ".git" and isinstance(worker, ControlledProbe):
            pending.append(worker)
            worker.ready.set()
            release.wait()
        return original(path, mode)

    git = Mock(return_value=("", "", 1))
    assert git_prefetch.is_partial(repo) is partial
    with patch.object(Path, "open", delayed_open):
        try:
            git_prefetch.prefetch(repo, SINCE, git)
            assert len(pending) == 1
            assert git_prefetch.is_partial(repo) is partial
        finally:
            release.set()
            for worker in pending:
                worker.finish()
    assert git_prefetch.is_partial(repo) is partial
    git.assert_not_called()


@pytest.mark.parametrize("pointer", [".git", "commondir"])
def test_stalled_pointer_leaves_history_under_its_deadline(linked: Path, pointer: str) -> None:
    entered = Event()
    release = Mock(wraps=Event())
    finished = Event()
    original = Path.open

    def stalled_open(path: Path, mode: str) -> IO[bytes]:
        if path.name == pointer and not entered.is_set():
            worker = current_thread()
            assert isinstance(worker, ControlledProbe)
            entered.set()
            worker.ready.set()
            release.wait()
            finished.set()
        return original(path, mode)

    with (
        patch.object(Path, "open", stalled_open),
        patch.object(
            ControlledProbe, "join", autospec=True, side_effect=ControlledProbe.join,
        ) as wait,
        patch.object(git_history, "time") as clock,
        patch.object(git_history, "_run", side_effect=TimeoutError) as run,
    ):
        clock.monotonic.return_value = 10.0
        try:
            history = git_history.read_history(linked, SINCE, limit=1)
            assert entered.is_set()
            assert not finished.is_set()
            wait.assert_called_once()
            worker = wait.call_args.args[0]
            assert worker.daemon
            assert 0 < wait.call_args.kwargs["timeout"] < 1
            # Another caller can still read the same files.
            assert git_prefetch.is_partial(linked)
        finally:
            release.set()
            for call in wait.call_args_list:
                call.args[0].finish()
        assert finished.is_set()
        # Neither side of the handoff should advance on a timer.
        worker.ready.wait.assert_called_once_with()
        release.wait.assert_called_once_with()
        worker.finish.assert_called_once_with()
    # A late, successful lookup must not start any extra Git commands.
    run.assert_called_once()
    _, command, deadline, _ = run.call_args.args
    assert "--numstat" in command
    assert deadline == 11.0
    assert history.status == "incomplete"


def test_completed_probe_prefetches_before_history(linked: Path) -> None:
    missing = "b" * 40
    git = RecordingGit([missing])

    def run(
        running: object, command: list[str], deadline: float, text_in: str | None,
    ) -> tuple[str, str, int]:
        assert command[:3] == ["git", "-C", str(linked)]
        assert deadline == 11.0
        if "--numstat" in command:
            assert git.batches == [[missing]]
            return "", "", 0
        return git(command[3:], text_in)

    with (
        patch.object(git_history, "time") as clock,
        patch.object(git_history, "_run", side_effect=run) as commands,
    ):
        clock.monotonic.return_value = 10.0
        history = git_history.read_history(linked, SINCE, limit=1)
    assert "--numstat" in commands.call_args.args[1]
    assert history.status == "complete"
    assert git.batches == [[missing]]


@pytest.mark.parametrize("symlink", [False, True])
def test_git_directory_detection_without_a_worker(tmp_path: Path, symlink: bool) -> None:
    repo = tmp_path / "reed"
    repo.mkdir()
    git_dir = tmp_path / "vault" if symlink else repo / ".git"
    git_dir.mkdir()
    if symlink:
        (repo / ".git").symlink_to(git_dir, target_is_directory=True)
    with patch("threading.Thread.start", side_effect=RuntimeError("can't start new thread")):
        assert not git_prefetch.is_partial(repo)
        promisor(git_dir)
        assert git_prefetch.is_partial(repo)


def test_unavailable_probe_leaves_normal_history_read(linked: Path) -> None:
    with (
        patch("threading.Thread.start", side_effect=RuntimeError("can't start new thread")),
        patch.object(git_history, "_run", return_value=("", "", 0)) as run,
    ):
        history = git_history.read_history(linked, SINCE, limit=1)
    run.assert_called_once()
    assert "--numstat" in run.call_args.args[1]
    assert history.status == "complete"


def test_pointer_timeout_reaches_caller(linked: Path) -> None:
    git = Mock()
    timeout = TimeoutError("pointer timed out")
    with patch.object(Path, "open", side_effect=timeout), pytest.raises(TimeoutError) as caught:
        git_prefetch.prefetch(linked, SINCE, git)
    assert caught.value is timeout
    git.assert_not_called()


@pytest.mark.parametrize("data", [b"", b"gitdir: \n", b"GITDIR: .\n", b"gitdir: .\0\n"])
def test_malformed_gitdir_skips_git(tmp_path: Path, data: bytes) -> None:
    repo = checkout(tmp_path, ".")
    promisor(repo)
    (repo / ".git").write_bytes(data)
    git = Mock()
    git_prefetch.prefetch(repo, SINCE, git)
    git.assert_not_called()


@pytest.mark.parametrize("data", [b"", b".\0\n"])
def test_malformed_commondir_skips_git(tmp_path: Path, data: bytes) -> None:
    git_dir = tmp_path / "vault" / "reed.git"
    repo = checkout(tmp_path, git_dir)
    promisor(git_dir)
    (git_dir / "commondir").write_bytes(data)
    git = Mock()
    git_prefetch.prefetch(repo, SINCE, git)
    git.assert_not_called()


@pytest.mark.parametrize("kind", ["dangling link", "directory"])
def test_unreadable_commondir_does_not_use_local_pack(tmp_path: Path, kind: str) -> None:
    git_dir = tmp_path / "vault" / "reed.git"
    repo = checkout(tmp_path, git_dir)
    promisor(git_dir)
    common = git_dir / "commondir"
    if kind == "dangling link":
        common.symlink_to("missing")
    else:
        common.mkdir()
    git = Mock()
    assert not git_prefetch.is_partial(repo)
    git_prefetch.prefetch(repo, SINCE, git)
    git.assert_not_called()


def test_commondir_link_reads_relative_to_git_directory(tmp_path: Path) -> None:
    git_dir = tmp_path / "vault" / "reed.git"
    repo = checkout(tmp_path, git_dir)
    promisor(git_dir / "shared")
    pointer = tmp_path / "pointer"
    pointer.write_bytes(b"shared\r\n")
    (git_dir / "commondir").symlink_to(pointer)
    assert git_prefetch.is_partial(repo)


@pytest.mark.parametrize("pointer", [".git", "commondir"])
def test_pointer_size_limit(tmp_path: Path, pointer: str) -> None:
    git_dir = tmp_path / "vault" / "reed.git"
    repo = checkout(tmp_path, "../vault/reed.git")
    promisor(git_dir)
    path = repo / ".git" if pointer == ".git" else git_dir / "commondir"
    target = b"gitdir: ../vault/reed.git" if pointer == ".git" else b"."
    data = target.ljust(1 << 20, b"\n")
    path.write_bytes(data)
    assert git_prefetch.is_partial(repo)
    path.write_bytes(data + b"\n")
    git = Mock()
    git_prefetch.prefetch(repo, SINCE, git)
    git.assert_not_called()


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

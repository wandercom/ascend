"""Failure diagnostics and process group cleanup for Git history reads."""

import signal
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from ascend.integrations import git_history


def failed_read(stderr: str) -> git_history.HistoryRead:
    with (
        patch.object(git_history.git_prefetch, "prefetch"),
        patch.object(git_history, "_run", return_value=("", stderr, 23)),
    ):
        return git_history.read_history(Path("sample"), "2025-01-01", limit=5)


def test_failure_redacts_url_login() -> None:
    result = failed_read(
        "\n  fatal: cannot read https://fake-user:fake-password@example.invalid/team/repo.git  \n"
        "more details\n"
    )
    assert result.status == "failed"
    assert result.reason == (
        "sample: git log failed: fatal: cannot read https://example.invalid/team/repo.git"
    )
    assert "fake-user" not in result.reason
    assert "fake-password" not in result.reason


@pytest.mark.parametrize("stderr", ["", " \t\n  \r\n"])
def test_failure_without_diagnostic_reports_exit_status(stderr: str) -> None:
    result = failed_read(stderr)
    assert result.status == "failed"
    assert result.records == []
    assert result.reason == "sample: git log failed: exit status 23"


def test_stop_groups_forces_only_survivors_after_grace() -> None:
    exiting = Mock(name="exits during grace")
    survivor = Mock(name="survives grace")
    now = 0.0
    signals = []

    def advance(seconds):
        nonlocal now
        now += seconds

    def alive(proc):
        return proc is survivor or now < git_history._GRACE_SECONDS / 2

    def record(proc, signum):
        signals.append((proc, signum, now))

    with (
        patch.object(git_history, "time") as clock,
        patch.object(git_history, "_group_alive", alive),
        patch.object(git_history, "_signal_group", record),
    ):
        clock.monotonic.side_effect = lambda: now
        clock.sleep.side_effect = advance
        git_history._stop_groups([exiting, survivor])

    assert [(proc, sig) for proc, sig, _ in signals] == [
        (exiting, signal.SIGTERM),
        (survivor, signal.SIGTERM),
        (survivor, getattr(signal, "SIGKILL", signal.SIGTERM)),
    ]
    (_, _, first_term), (_, _, second_term), (_, _, forced) = signals
    assert forced - max(first_term, second_term) >= git_history._GRACE_SECONDS

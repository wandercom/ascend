"""Only actual file changes count when commit bodies quote git numstat rows."""

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.config import GIT_LOG_TIMEOUT_SECONDS
from ascend.integrations import git_history
from ascend.integrations.github_metrics import slice_metrics
from ascend.integrations.github_window import read_github
from ascend.sync_windows import Window

from .git_history_support import History
from .sync_watermark_support import HOUR, START

WINDOW = Window(since=START - 12 * HOUR, until=START)
MEMBERS = [{"github": "nemi"}, {"github": "veli"}, {"github": "liri"}]


@pytest.fixture(params=[0, 11])
def git_log_clock(request: pytest.FixtureRequest) -> Iterator[None]:
    """Simulate immediate and slow history reads without timing real local commands."""
    log_seconds = request.param
    communicate = subprocess.Popen.communicate
    elapsed = 0.0

    def advance(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    def wait(proc, input=None, timeout=None):
        if proc.args[:2] == ["git", "-C"] and proc.args[3:4] == ["log"]:
            advance(log_seconds)
            if timeout is not None and log_seconds > timeout:
                raise subprocess.TimeoutExpired(proc.args, timeout)
        return communicate(proc, input)

    with (
        patch.object(subprocess.Popen, "communicate", wait),
        patch.object(git_history, "time") as clock,
    ):
        clock.monotonic.side_effect = lambda: elapsed
        clock.sleep.side_effect = advance
        yield


@pytest.fixture
def ws(tmp_path: Path, git_log_clock: None) -> Iterator[History]:
    # Use History's local git and gh stub. The window reader takes its roster directly.
    with patch.object(History, "run"):
        history = History(tmp_path)
    (history.repo / "src").mkdir()
    history.direct(orbit={"delay": 0})  # Record attempts without the timed worker gate.
    with patch.dict(os.environ, history.settings, clear=True):
        yield history


def collect(ws: History) -> dict:
    read = read_github(MEMBERS, str(ws.repo.parent), "sample", WINDOW, START, workers=1)
    assert read.status == "complete", read.reason
    assert (ws.home / "attempts").read_text().splitlines() == ["orbit"]
    # The worker gate runs in another process with its own real timeout.
    assert not (ws.home / "events").exists()
    return slice_metrics(read, WINDOW)


def test_quoted_production_lines(ws: History) -> None:
    (ws.repo / "src/wave.py").write_text("a\nb\nc\n")
    ws.change(1, "Add wave\n\n80\t1\tsrc/shadow.py", "Nemi")

    metrics = collect(ws)["nemi"]
    assert metrics["prod_lines_added"] == 3
    assert metrics["prod_lines_deleted"] == 0
    assert metrics["files_touched"] == 1


def test_quoted_test_lines_leave_ratio_unchanged(ws: History) -> None:
    (ws.repo / "src/kite.py").write_text("a\n" * 8)
    (ws.repo / "tests").mkdir()
    (ws.repo / "tests/test_kite.py").write_text("a\nb\n")
    ws.change(1, "Test kite\n\n7\t0\ttests/test_shadow.py", "Nemi")

    metrics = collect(ws)["nemi"]
    assert metrics["prod_lines_added"] == 8
    assert metrics["test_lines_added"] == 2
    assert metrics["test_ratio"] == 0.2


def test_empty_commit_quoting_binary_touches_no_files(ws: History) -> None:
    stamp = (START - HOUR).isoformat()
    ws.git("-c", "user.name=Nemi", "-c", "user.email=nemi@example.invalid",
           "commit", "--allow-empty", "-qm", "Record example\n\n-\t-\tassets/echo.png",
           GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)

    metrics = collect(ws)["nemi"]
    assert metrics["commits_count"] == 1
    assert metrics["files_touched"] == 0


def test_real_binary_repair_alongside_a_quoted_binary(ws: History) -> None:
    (ws.repo / "assets").mkdir()
    chart = ws.repo / "assets/chart.png"
    chart.write_bytes(b"\x00first")
    ws.change(2, "Add chart", "Nemi")
    chart.write_bytes(b"\x00second")
    ws.change(1, "Fix chart\n\n-\t-\tassets/echo.png", "Veli")

    metrics = collect(ws)
    assert metrics["nemi"]["fixed_by_others"] == 1
    assert metrics["veli"]["fixes_others"] == 1
    # Only the first author of a path gets files_touched credit in the window.
    assert metrics["nemi"]["files_touched"] == 1
    assert metrics["veli"]["files_touched"] == 0


def test_quoted_path_in_fix_gives_no_repair_credit(ws: History) -> None:
    (ws.repo / "src/tide.py").write_text("tide = 1\n")
    ws.change(2, "Add tide", "Nemi")
    (ws.repo / "notes.md").write_text("Tide notes\n")
    ws.change(1, "Fix notes\n\n1\t1\tsrc/tide.py", "Veli")

    metrics = collect(ws)
    for handle in ("nemi", "veli"):
        assert metrics[handle]["files_touched"] == 1
        assert metrics[handle]["fixed_by_others"] == 0
        assert metrics[handle]["fixes_others"] == 0


def test_coauthor_after_quoted_row_gets_credit(ws: History) -> None:
    (ws.repo / "src/wave.py").write_text("wave = 1\n")
    ws.change(1, "Add wave\n\n12\t0\tsrc/ghost.py\n\nCo-authored-by: Liri <liri@example.invalid>",
              "Nemi")

    metrics = collect(ws)
    assert metrics["liri"]["coauthored_commits"] == 1
    assert metrics["nemi"]["prod_lines_added"] == 1


def test_body_keeps_a_row_identical_to_the_real_change(ws: History) -> None:
    ws.change(24, "Seed", wave="old\n")
    body = "Previous output\n\n1\t1\twave.py\n\nEnd of example"
    ws.change(1, "Update wave\n\n" + body, wave="new\n")

    # A full local repository needs only one command for both the body and the stats.
    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as command:
        history = git_history.read_history(
            ws.repo, WINDOW.since.isoformat(), limit=GIT_LOG_TIMEOUT_SECONDS,
        )
    command.assert_called_once()
    assert history.status == "complete", history.reason
    record, = history.records
    assert record["message"] == "Update wave"
    assert record["body"].rstrip("\n") == body
    assert record["files"] == [("wave.py", 1, 1)]

"""Addendum C: count real upload-pack sessions, including Git's internal lazy fetches."""
import json
import shlex
from pathlib import Path

import pytest

from .git_history_support import History
from .sync_watermark_support import HOUR, START, source


def clone(home: Path, *, partial: bool = True, **limits: int) -> History:
    ws = History(home, **limits)
    target = ws.repo
    ws.repo = target.rename(home / "origin")
    ws.git("config", "uploadpack.allowFilter", "true")
    ws.git("config", "uploadpack.allowAnySHA1InWant", "true")
    ws.change(16, "Initial", motor="speed = 0\n")
    for i in range(1, 10):
        ws.change(10 - i, f"Revision {i}", motor=f"speed = {i}\n")
    ws.settings["GIT_ALLOW_PROTOCOL"] = "file"
    options = ["--filter=blob:none"] if partial else []
    ws.git("clone", *options, ws.repo.as_uri(), str(target))
    ws.repo = target
    # Count after checkout. This also sees fetches that bypass the PATH wrapper.
    server = home / "serve"
    server.write_text('#!/bin/sh\necho request >> "$HOME/served"\nexec "$REAL_GIT" upload-pack "$@"\n')
    server.chmod(0o755)
    ws.git("config", "remote.origin.uploadpack", shlex.quote(str(server)))
    return ws


def complete(ws: History) -> None:
    result = ws.data("sync")
    for name in ("github", "snapshots"):
        source(result["sources"][name], "complete", START - 12 * HOUR, START, START, True)
    # Initial is outside the window. Each of nine replacements adds and removes one line.
    assert ws.sql("""SELECT json_extract(metrics,'$.commits_count'),
                     json_extract(metrics,'$.prod_lines_added'),
                     json_extract(metrics,'$.prod_lines_deleted')
                     FROM performance_snapshots""") == [(9, 9, 9)]


@pytest.mark.parametrize("partial", [False, True])
def test_clone_figures(tmp_path: Path, partial: bool) -> None:
    """C.a Missing old blobs must not change stored history or line totals."""
    ws = clone(tmp_path, partial=partial)
    complete(ws)
    if not partial:
        assert len((tmp_path / "served").read_text().splitlines()) == 1


def test_requests(tmp_path: Path) -> None:
    """C.b Per-commit downloads would make large repositories slow again."""
    ws = clone(tmp_path)
    complete(ws)
    # One normal fetch plus one batch for the nine missing versions.
    requests = (tmp_path / "served").read_text().splitlines()
    assert len(requests) == 2


def test_fallback(tmp_path: Path) -> None:
    """C.c A refused batch must still allow normal on-demand downloads."""
    ws = clone(tmp_path)
    ws.settings["BATCH_FAULT"] = "error"
    complete(ws)


@pytest.mark.parametrize("batch,history", [(4, 0), (1.3, 1.3)])
def test_batch_timeout(tmp_path: Path, batch: float, history: float) -> None:
    """C.d An over-budget prefetch must not let sync publish a complete window."""
    ws = clone(tmp_path, git_log_timeout_seconds=2)
    # The second pair exceeds the budget only in combination. Separate
    # two-second timers for fetch and log would incorrectly let it through.
    ws.settings["BATCH_FAULT"] = str(batch)
    ws.direct(orbit={"delay": history})
    result = json.loads(ws.invoke("sync", "--json").stdout)
    for name in ("github", "snapshots"):
        source(result["sources"][name], "incomplete", START - 12 * HOUR, START, None, False)
    assert result["sources"]["github"]["reason"] == "orbit: git log timed out after 2 seconds"
    assert ws.rows() == []

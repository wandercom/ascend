"""Addendum A: reject unusable history settings and allow repair."""
import json
from pathlib import Path

import pytest

from .git_history_support import History
from .sync_watermark_support import HOUR, START, source


@pytest.mark.parametrize("key", ["git_workers", "git_log_timeout_seconds"])
@pytest.mark.parametrize("bad", [0, -2, "many"])
def test_invalid_setting(tmp_path: Path, key: str, bad: int | str) -> None:
    """A Bad settings must stop sync before writes and remain repairable from the CLI."""
    ws = History(tmp_path)
    ws.run("sync")
    rows = ws.rows()
    marks = ws.data("doctor")["watermarks"]
    ws.commit(START + HOUR)
    ws.now += 2 * HOUR
    config = ws.db.parent / "config.yaml"
    original = config.read_text()
    rejected = ws.invoke("config", "set", key, str(bad))
    after_set = config.read_text()

    config.write_text(json.dumps(json.loads(original) | {key: bad}))
    blocked = ws.invoke("sync")
    for result in (blocked, rejected):
        assert result.returncode == 2, (result.stdout, result.stderr)
        assert len(result.stderr.splitlines()) == 1
        assert key in result.stderr
    assert after_set == original
    assert ws.rows() == rows

    ws.run("config", "set", key, "1")
    repaired = ws.data("doctor")["watermarks"]
    for name in ("github", "snapshots", "slack", "linear"):
        assert repaired[name]["watermark"] == marks[name]["watermark"]
    result = ws.data("sync")
    for name in ("github", "snapshots"):
        source(result["sources"][name], "complete", START, ws.now, ws.now, True)
    assert result["github"]["results"][0]["commits_count"] == 1

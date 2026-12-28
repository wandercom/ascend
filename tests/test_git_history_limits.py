"""Normative history contract, items 1–4 and 8."""
import json
from pathlib import Path

from .git_history_support import History
from .sync_watermark_support import HOUR, START, source, utc


def held(ws: History, before: list[tuple], status: str) -> str:
    result = json.loads(ws.invoke("sync", "--json").stdout)
    marks = ws.data("doctor")["watermarks"]
    for name in ("github", "snapshots"):
        source(result["sources"][name], status, START, ws.now, START, False)
        assert utc(marks[name]["watermark"]) == START
    for name in ("linear", "slack"):
        assert utc(marks[name]["watermark"]) == ws.now
    assert ws.rows() == before
    return result["sources"]["github"]["reason"]


def test_timeout_recovery(tmp_path: Path) -> None:
    """#2 A stalled repo must neither lose the healthy repo's work nor duplicate it on retry."""
    ws = History(tmp_path, git_log_timeout_seconds=1)
    ws.run("sync")
    before = ws.rows()
    ws.commit(START + HOUR)
    ws.select("ripple")
    ws.commit(START + 2 * HOUR)
    ws.now += 3 * HOUR
    ws.direct(orbit={"delay": 3})
    reason = "orbit: git log timed out after 1 seconds"
    assert held(ws, before, "incomplete") == reason
    attempts = tmp_path / "attempts"
    assert attempts.read_text().splitlines() == ["orbit"]

    partial = json.loads(ws.invoke("sync-github", "--json").stdout)
    source(partial["source"], "incomplete", START, ws.now, START, False)
    assert partial["source"]["reason"] == reason
    member, = partial["results"]
    assert member["commits_count"] == 1
    assert [c["repo"] for c in member["commits"]] == ["ripple"]
    assert attempts.read_text().splitlines() == ["orbit", "orbit"]

    ws.direct()
    recovered = ws.data("sync")
    for name in ("github", "snapshots"):
        source(recovered["sources"][name], "complete", START, ws.now, ws.now, True)
    rows = ws.rows()
    assert rows[:len(before)] == before
    new, = rows[len(before):]
    assert json.loads(new[4])["commits_count"] == 2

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


def test_slow_default(tmp_path: Path) -> None:
    """#1,8 A healthy large repository must survive the former 15-second cutoff."""
    ws = History(tmp_path)
    ws.commit(START - HOUR)
    ws.direct(orbit={"delay": 16})
    result = ws.data("sync")
    for name in ("github", "snapshots"):
        source(result["sources"][name], "complete", START - 12 * HOUR, START, START, True)
    assert result["github"]["results"][0]["commits_count"] == 1
    assert ws.sql("SELECT json_extract(metrics,'$.commits_count') FROM performance_snapshots") == [(1,)]


def test_open_pipes(tmp_path: Path) -> None:
    """#3 An orphan holding output open must neither stall sync nor survive timeout."""
    import fcntl
    import time

    ws = History(tmp_path, git_log_timeout_seconds=2)
    ws.direct(orbit={"child": True})
    started = time.monotonic()
    try:
        result = ws.invoke("sync-github", "--json")
        elapsed = time.monotonic() - started
        assert (tmp_path / "ready").exists()
        assert 1.8 < elapsed < 12
        info = json.loads(result.stdout)["source"]
        assert info["status"] == "incomplete"
        assert info["reason"] == "orbit: git log timed out after 2 seconds"
        with (tmp_path / "lease").open() as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        (tmp_path / "stop").touch()
        if (tmp_path / "ready").exists():
            with (tmp_path / "lease").open() as lease:
                fcntl.flock(lease, fcntl.LOCK_EX)


def test_nonzero(tmp_path: Path) -> None:
    """#4 Git errors mentioning timeout must remain failures without leaking other output."""
    ws = History(tmp_path)
    ws.run("sync")
    before = ws.rows()
    ws.commit(START + HOUR)
    ws.now += 2 * HOUR
    line = "fatal: invalid timeout " + "x" * 160
    ws.direct(orbit={"error": "  \n\t " + line + "  \nprivate detail"})
    expected = "orbit: git log failed: " + line[:160]
    assert held(ws, before, "failed") == expected
    summary = ws.invoke("sync")
    assert expected in summary.stdout
    assert "private detail" not in summary.stdout
    assert "private stdout" not in summary.stdout


def test_mixed_errors(tmp_path: Path) -> None:
    """#4 A timeout must not hide a harder failure or flood the summary with errors."""
    ws = History(tmp_path, git_log_timeout_seconds=2)
    names = ["amber", "birch", "cedar", "dune", "elm", "frost"]
    for name in names:
        ws.select(name)
        ws.commit(START - HOUR)
    ws.direct(orbit={"delay": 4}, **{n: {"error": "  bad " + n + "  \nsecret"} for n in names})
    info = json.loads(ws.invoke("sync-github", "--json").stdout)["source"]
    assert info["status"] == "failed"
    *entries, rest = info["reason"].split("; ")
    assert rest == "and 2 more"
    allowed = {f"{n}: git log failed: bad {n}" for n in names}
    allowed.add("orbit: git log timed out after 2 seconds")
    assert len(entries) == len(set(entries)) == 5
    assert set(entries) <= allowed
    ws.run("config", "set", "git_workers", "1")
    serial = json.loads(ws.invoke("sync-github", "--json").stdout)["source"]
    assert serial["reason"] == info["reason"]

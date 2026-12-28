import json
from pathlib import Path

import pytest

from .sync_watermark_support import DAY, HOUR, START, Workspace, source, utc


def test_open_inventory(tmp_path: Path) -> None:
    """#5 A busy repository must not silently lose its older open PRs."""
    ws = Workspace(tmp_path)
    for n in range(121):
        ws.pull(START - (n + 1) * HOUR, opened=True)
    result = ws.data("sync-github")
    inventory = result["results"][0]["prs"]["open"]
    assert len(inventory) == 121
    assert {pr["number"] for pr in inventory} == set(range(1, 122))
    source(result["source"], "complete", START - 12 * HOUR, START, START, True)


def test_weekend(tmp_path: Path) -> None:
    """#1,2,4,6 Monday must resume at Friday noon and preserve both weekend days."""
    ws = Workspace(tmp_path)
    first = ws.data("sync")
    assert {"github", "linear", "slack", "snapshots"} <= first.keys()
    for name in ("github", "snapshots"):
        source(first["sources"][name], "complete", START - 12 * HOUR, START, START, True)
    ws.pull(START + DAY)
    ws.pull(START + 2 * DAY)
    ws.commit(START + DAY)
    ws.now += 3 * DAY
    result = ws.data("sync")
    for name in ("github", "snapshots"):
        source(result["sources"][name], "complete", START, ws.now, ws.now, True)
    assert ws.sql("""SELECT date, sum(json_extract(metrics,'$.prs_merged')),
                     sum(json_extract(metrics,'$.commits_count'))
                     FROM performance_snapshots GROUP BY date ORDER BY date""") == [
        ("2026-12-04", 0, 0), ("2026-12-05", 1, 1),
        ("2026-12-06", 1, 0), ("2026-12-07", 0, 0)]


def test_busy_repository(tmp_path: Path) -> None:
    """#5 Long reads must preserve every merge, even at split boundaries."""
    ws = Workspace(tmp_path)
    for n in range(241):
        ws.pull(START - (241 - n) * HOUR)
    result = ws.data("sync", "--hours", "241")
    merged = result["github"]["results"][0]["prs"]["merged"]
    assert sorted(pr["number"] for pr in merged) == list(range(1, 242))
    assert ws.sql("SELECT sum(json_extract(metrics,'$.prs_merged')) FROM performance_snapshots") == [(241,)]
    for name in ("github", "snapshots"):
        source(result["sources"][name], "complete", START - 241 * HOUR, START, START, True)


@pytest.mark.parametrize("opened,count", [(False, 100), (True, 101)])
def test_indivisible_second(tmp_path: Path, opened: bool, count: int) -> None:
    """#3,5 Even an exact cap in one second can hide work and must block progress."""
    ws = Workspace(tmp_path)
    ws.run("sync")
    before = ws.rows()
    for _ in range(count):
        ws.pull(START + HOUR, opened=opened)
    ws.now += 2 * HOUR
    result = ws.invoke("sync", "--json")
    sources = json.loads(result.stdout)["sources"]
    for name in ("github", "snapshots"):
        source(sources[name], "incomplete", START, ws.now, START, False)
    assert ws.rows() == before
    marks = ws.data("doctor")["watermarks"]
    for name in ("github", "snapshots"):
        assert utc(marks[name]["watermark"]) == START

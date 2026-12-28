from pathlib import Path

from .sync_watermark_support import DAY, HOUR, START, Workspace, source


def test_open_inventory(tmp_path: Path) -> None:
    """#5 A busy repository must not silently lose its older open PRs."""
    ws = Workspace(tmp_path)
    for n in range(121):
        ws.pull(START - (n + 1) * HOUR, opened=True)
    result = ws.data("sync-github")
    assert len(result["results"][0]["prs"]["open"]) == 121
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

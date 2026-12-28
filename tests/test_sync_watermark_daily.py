"""Addenda 1 and 2. Compare the same work under different sync schedules."""
import json
from datetime import datetime
from pathlib import Path

from .sync_watermark_support import DAY, HOUR, START, Workspace

READINGS = {"open_prs", "stale_hours", "rotting_prs", "prs_opened", "issues_in_progress"}
RANGE = ("--from", "2026-12-04", "--to", "2026-12-04")


def issue(n: int, at: datetime, state: str, label: str) -> dict:
    kind = {"Done": "completed", "In Progress": "started"}[state]
    return dict(id=f"00000000-0000-4000-8000-{n:012d}", identifier=f"ORB-{n}",
                title="Orbit change", createdAt=(at - DAY).isoformat(), updatedAt=at.isoformat(),
                completedAt=at.isoformat() if kind == "completed" else None,
                state={"name": state, "type": kind},
                assignee={"name": "quillbot", "displayName": "quillbot"},
                labels={"nodes": [{"name": label}]}, priority=2,
                url=f"https://example.invalid/issues/{n}", history={"nodes": []})


def history(home: Path, split: bool) -> Workspace:
    ws = Workspace(home, configured=True)
    ws.pull(START - 3 * HOUR, opened=True)
    ws.pull(START - 2 * HOUR)
    issues = home / "issues.json"
    if split:
        ws.pull(START - 5 * HOUR, opened=True)
        issues.write_text(json.dumps([issue(i, START - HOUR, "In Progress", "task")
                                      for i in range(10)]))
        ws.run("sync")
        before = ws.rows()
        assert len(before) == 1
        # The extra open PR and two issues leave the active inventory.
        ws.pulls[-1]["state"] = "CLOSED"
    ws.now += 4 * HOUR
    ws.pull(START + 2 * HOUR)
    issues.write_text(json.dumps([issue(i, START + HOUR, "In Progress", "task")
                                  for i in range(8)]))
    ws.run("sync", "--hours", "16")
    if split:
        assert len(ws.rows()) == 2 and ws.rows()[0] == before[0]
    else:
        assert len(ws.rows()) == 1
    return ws


def test_daily_reports(tmp_path: Path) -> None:
    """Extra syncs must not double-weight WIP, inflate open counts or depress daily scores."""
    whole = history(tmp_path / "whole", False)
    split = history(tmp_path / "split", True)
    report = whole.data("report-performance", *RANGE)
    assert report["metrics"]["prs_merged"] == 2
    assert report["metrics"]["prs_opened"] == 1
    assert report["metrics"]["issues_in_progress"] == 8
    assert 0 < report["avg_score"] < 100
    assert report["snapshots_count"] == 1
    other = split.data("report-performance", *RANGE)
    for key in ("avg_score", "metrics", "snapshots_count", "velocity", "momentum",
                "status", "source_availability"):
        assert other[key] == report[key], key
    # WIP of eight puts this member on the risk dashboard. The earlier
    # reading of ten must neither inflate the average nor generate another day.
    baseline, = whole.data("coach-risks")
    actual, = split.data("coach-risks")
    assert baseline["details"]["avg_wip"] == 8
    for key in ("details", "signals", "risk_score"):
        assert actual[key] == baseline[key], key


def test_history_readings(tmp_path: Path) -> None:
    """Backfill must not project today's inventory backwards or dilute earlier event ratios."""
    ws = Workspace(tmp_path, configured=True)
    ws.pull(START - 2 * DAY, author="duskforge")
    ws.pulls[-1]["latestReviews"] = [{"author": {"login": "quillbot"}, "state": "APPROVED",
                                      "submittedAt": (START - 2 * DAY).isoformat()}]
    ws.pull(START - 2 * DAY)
    ws.pull(START - HOUR)
    ws.pull(START - 3 * HOUR, opened=True)
    (tmp_path / "issues.json").write_text(json.dumps([
        issue(1, START - 2 * DAY, "Done", "bug"),
        issue(2, START - HOUR, "In Progress", "task")]))
    for path, at in (("tests/test_orbit.py", START - 2 * DAY), ("orbit.py", START - HOUR)):
        file = ws.repo / path
        file.parent.mkdir(exist_ok=True)
        file.write_text("orbit = 1\n")
        ws.git("add", path)
        ws.commit(at)
    ws.run("sync", "--since", "2026-12-02")
    early, idle, latest = [json.loads(m) for m, in ws.sql(
        "SELECT metrics FROM performance_snapshots ORDER BY date")]
    for row in (early, idle, latest):
        assert row["source_availability"]["github"] == "observed"
    for row in (early, idle):
        assert all(row.get(key) is None for key in READINGS)
    assert READINGS <= latest.keys()
    assert latest["open_prs"] == latest["prs_opened"] == latest["issues_in_progress"] == 1
    assert early["reviews_given"] == 1 and latest["reviews_given"] == 0
    assert early["review_avg_criticality"] > latest["review_avg_criticality"]
    assert (early["bug_share"], latest["bug_share"]) == (1, 0)
    assert (early["test_ratio"], latest["test_ratio"]) == (1, 0)
    report = ws.data("report-performance", "--from", "2026-12-02", "--to", "2026-12-04")
    assert report["source_availability"]["github"]["observed"] == 3
    assert report["metrics"]["prs_merged"] == 2
    assert report["metrics"]["commits_count"] == 2
    assert report["metrics"]["prs_opened"] == 1
    engineer = ws.data("report-analysis", "--days", "3")["engineers"][0]
    assert engineer["has_data"] is True
    assert engineer["metrics"]["prs_merged"] == 2
    assert engineer["metrics"]["commits"] == 2


def test_day_score_and_partial_coverage(tmp_path: Path) -> None:
    """A legacy score must survive, busy days cap at 100 and one missing read blocks coverage."""
    ws = Workspace(tmp_path)
    # Synthetic stored data isolates readers from the writer. The single row's
    # deliberately atypical score must survive even if its counters suggest zero.
    metrics = dict(commits_count=0, prs_merged=0, prs_opened=0, reviews_given=0,
                   coauthored_commits=0, issues_in_progress=0, issues_completed=0,
                   source_availability={"github": "observed", "linear": "observed"})
    ws.sql(f"""INSERT INTO performance_snapshots(member_id,date,source,metrics,score)
               SELECT id,'2026-12-03','sync','{json.dumps(metrics)}',34 FROM members""")
    assert ws.data("report-performance", "--from", "2026-12-03", "--to", "2026-12-03")["avg_score"] == 34

    # Supply the public storage format even to pre-change readers. Automatic
    # migration is exercised separately by test_legacy_database.
    existing = {c[1] for c in ws.sql("PRAGMA table_info(performance_snapshots)")}
    for column in ("window_start", "window_end"):
        if column not in existing:
            ws.sql(f"ALTER TABLE performance_snapshots ADD COLUMN {column} TEXT")
    # Two slices carry enough work to exceed the daily ceiling. The last day
    # has a missing first read and an observed second read (inserted first).
    for day, start, end, state in [(4, 6, 12, "observed"), (4, 12, 18, "observed"),
                                   (5, 12, 18, "observed"), (5, 6, 12, "unavailable")]:
        date = f"2026-12-{day:02}"
        metrics["source_availability"]["github"] = state
        metrics["commits_count"] = 80 if day == 4 else 0
        score = 80 if day == 4 else 0
        ws.sql(f"""INSERT INTO performance_snapshots
                   (member_id,date,source,metrics,score,window_start,window_end)
                   SELECT id,'{date}','sync','{json.dumps(metrics)}',{score},
                   '{date}T{start:02}:00:00Z','{date}T{end:02}:00:00Z' FROM members""")
    period = ("--from", "2026-12-03", "--to", "2026-12-04")
    report = ws.data("report-performance", *period)
    assert report["avg_score"] == (34 + 100) / 2
    assert report["metrics"]["commits_count"] == 160
    assert report["source_availability"]["github"]["observed"] == 2
    partial = ws.data("report-performance", "--from", "2026-12-05", "--to", "2026-12-05")
    assert partial["source_availability"]["github"]["observed"] == 0
    assert partial["metrics"]["commits_count"] is None

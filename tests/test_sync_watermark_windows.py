"""Normative histories from the sync windows, stored rows and reports contracts."""
import json
from datetime import timedelta
from pathlib import Path

from .sync_watermark_support import DAY, HOUR, START, Workspace, source, utc


def spans(ws: Workspace, handle: str = "quillbot") -> list[tuple]:
    return sorted((utc(a), utc(b), date, json.loads(metrics)["prs_merged"])
                  for a, b, date, metrics, login in ws.sql("""
                      SELECT window_start, window_end, date, metrics, github
                      FROM performance_snapshots JOIN members ON members.id = member_id
                  """) if login == handle)


def test_backfill(tmp_path: Path) -> None:
    """#2,4,6 UTC midnight must not shift late Chicago merges or erase empty days."""
    ws = Workspace(tmp_path)
    # Chicago midnight is 06:00 UTC in December. Include left, exclude right.
    midnight = START - 12 * HOUR
    for time in (midnight - 49 * HOUR, midnight - 2 * DAY, midnight - HOUR, midnight, START):
        ws.pull(time)
    result = ws.data("sync", "--since", "2026-12-02")
    source(result["sources"]["snapshots"], "complete", midnight - 2 * DAY, START, START, True)
    assert spans(ws) == [
        (midnight - 2 * DAY, midnight - DAY, "2026-12-02", 1),
        (midnight - DAY, midnight, "2026-12-03", 1),
        (midnight, START, "2026-12-04", 1)]
    ws.now += 2 * DAY
    ws.run("sync")
    assert spans(ws)[3:] == [
        (START, midnight + DAY, "2026-12-04", 1),
        (midnight + DAY, midnight + 2 * DAY, "2026-12-05", 0),
        (midnight + 2 * DAY, ws.now, "2026-12-06", 0)]


def test_double_run(tmp_path: Path) -> None:
    """#4 A second run must neither rewrite history nor count its boundary twice."""
    ws = Workspace(tmp_path, configured=True)
    ws.commit(START - HOUR)
    ws.pull(START - HOUR)
    ws.pull(START)
    ws.run("sync")
    original = ws.rows()
    ws.run("sync")
    assert ws.rows() == original
    ws.now += HOUR
    ws.run("sync", "--hours", "3")
    assert ws.rows()[:len(original)] == original
    assert spans(ws) == [(START - 12 * HOUR, START, "2026-12-04", 1),
                         (START, ws.now, "2026-12-04", 1)]

    # The overlap run has now consumed the merge exactly at START. The next
    # five minutes have no events, whether or not sync appends an idle row.
    totals = """SELECT date, sum(json_extract(metrics,'$.prs_merged')),
                       sum(json_extract(metrics,'$.commits_count'))
                FROM performance_snapshots GROUP BY date ORDER BY date"""
    day = ("report-performance", "--from", "2026-12-04", "--to", "2026-12-04")
    expected = [("2026-12-04", 2, 1)]
    assert ws.sql(totals) == expected
    before = ws.data(*day)
    assert before["avg_score"] > 0
    assert before["metrics"]["prs_merged"] == 2
    assert before["metrics"]["commits_count"] == 1
    ws.now += timedelta(minutes=5)
    ws.run("sync")
    assert ws.sql(totals) == expected
    after = ws.data(*day)
    assert after["avg_score"] == before["avg_score"]
    assert after["metrics"] == before["metrics"]


def test_gap_and_member(tmp_path: Path) -> None:
    """#1–4 A partial roster or late override must not skip the uncovered pieces."""
    ws = Workspace(tmp_path)
    ws.add("emberbot")
    ws.run("sync")
    for handle in ("quillbot", "emberbot"):
        for hour in (0, 2, 4, 6):
            ws.pull(START + hour * HOUR, handle)
    ws.now += 3 * HOUR
    result = ws.data("sync", "--member", "quillbot")
    for name in ("github", "snapshots"):
        source(result["sources"][name], "complete", START, ws.now, START, False)
    assert spans(ws)[-1] == (START, ws.now, "2026-12-04", 2)
    assert len(spans(ws, "emberbot")) == 1
    ws.now += 3 * HOUR
    result = ws.data("sync", "--hours", "2")
    for name in ("github", "snapshots"):
        source(result["sources"][name], "complete", START + 4 * HOUR, ws.now, START, False)
    for handle in ("quillbot", "emberbot"):
        assert spans(ws, handle)[-1] == (START + 4 * HOUR, ws.now, "2026-12-04", 1)
    before = ws.rows()
    ws.now += HOUR
    result = ws.data("sync")
    for name in ("github", "snapshots"):
        source(result["sources"][name], "complete", START, ws.now, ws.now, True)
    assert ws.rows()[:len(before)] == before
    for handle, pieces in [
        ("quillbot", [(0, 3, 2), (3, 4, 0), (4, 6, 1), (6, 7, 1)]),
        ("emberbot", [(0, 4, 2), (4, 6, 1), (6, 7, 1)]),
    ]:
        assert spans(ws, handle)[1:] == [
            (START + a * HOUR, START + b * HOUR, "2026-12-04", count)
            for a, b, count in pieces]


def test_legacy_database(tmp_path: Path) -> None:
    """#4 First use must migrate v3 without rewriting even the original JSON bytes."""
    ws = Workspace(tmp_path)
    # v3 at b3938bd. No later tables (including empty ones) may assist migration.
    pinned = {
        "schema_version", "teams", "members", "member_flags", "team_members",
        "meetings", "meetings_fts", "meeting_items", "goals", "performance_snapshots",
        "coaching_entries", "schedules", "flags", "investigations", "consequential_actions",
    }
    # Virtual tables manage their own shadow tables.
    tables = ws.sql("""SELECT name FROM pragma_table_list
                       WHERE schema='main' AND type IN ('table','virtual')""")
    for name, in tables:
        if name not in pinned and not name.startswith("sqlite_"):
            quoted = name.replace('"', '""')
            ws.sql(f'DROP TABLE "{quoted}"')
    ws.sql("DROP TABLE performance_snapshots")
    ws.sql("""CREATE TABLE performance_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT, member_id INTEGER NOT NULL REFERENCES members(id),
        date TEXT NOT NULL, source TEXT NOT NULL, metrics TEXT NOT NULL, score REAL,
        created_at TEXT NOT NULL DEFAULT (datetime('now')))""")
    ws.sql("DELETE FROM schema_version")
    ws.sql("INSERT INTO schema_version(version) VALUES (3)")
    ws.sql("""INSERT INTO performance_snapshots
              SELECT 42,id,'2026-11-01','github','{ "prs_merged" : 3 }',8.5,'2026-11-02 01:23:45'
              FROM members""")
    original = ws.rows()[0]
    ws.pull(START - HOUR)
    ws.run("sync")
    columns = {row[1]: (row[2].upper(), row[3]) for row in ws.sql("PRAGMA table_info(performance_snapshots)")}
    for key in ("window_start", "window_end"):
        assert columns[key] == ("TEXT", 0)
    assert ws.sql("""SELECT id,member_id,date,source,metrics,score,created_at,window_start,window_end
                     FROM performance_snapshots WHERE id=42""") == [original + (None, None)]
    (start, end, merged), = ws.sql("""
        SELECT window_start, window_end, json_extract(metrics,'$.prs_merged')
        FROM performance_snapshots WHERE id != 42""")
    assert (utc(start), utc(end), merged) == (START - 12 * HOUR, START, 1)
    saved = ws.data("doctor")["watermarks"]
    for name in ("github", "snapshots"):
        assert utc(saved[name]["watermark"]) == START


def test_fortnight(tmp_path: Path) -> None:
    """#8 A skipped Wednesday, weekends and a duplicate must not distort the weekly rate."""
    ws = Workspace(tmp_path)
    # Dec 4–18, one noon merge per day, syncing at 23:00 local (next UTC date).
    # Two extra merges on Dec 4 distinguish a 15-day sum from dropping Dec 5.
    ws.pull(START - HOUR)
    ws.pull(START - 2 * HOUR)
    for day in range(15):
        ws.pull(START + day * DAY)
        ws.now = START + day * DAY + 11 * HOUR
        if day in (1, 2, 5, 8, 9):
            continue
        if day == 0:
            ws.run("sync", "--hours", "16")
        else:
            ws.run("sync")
        if day == 6:
            ws.run("sync")
    metrics = ws.data("report-analysis", "--days", "14")["engineers"][0]["metrics"]
    assert metrics["merges_per_week"] == 14 / 2
    assert ws.sql("""SELECT date, sum(json_extract(metrics,'$.prs_merged'))
                     FROM performance_snapshots GROUP BY date ORDER BY date""") == [
        (f"2026-12-{day:02}", 3 if day == 4 else 1) for day in range(4, 19)]

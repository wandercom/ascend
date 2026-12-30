"""Team reports follow workspace dates across changes in the UTC offset."""

import json
import random
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from ascend import audit, clock, config
from ascend.commands import report
from ascend.db import init_db
from ascend.integrations.window_snapshot import store_window
from ascend.sync_windows import SOURCES, Window
from tests.test_reports import _capture_json

MINUTE = timedelta(minutes=1)
CHANGES = (
    ("America/Chicago", "2026-03-08T08:00Z"),
    ("America/Chicago", "2026-11-01T07:00Z"),
    ("Europe/Berlin", "2026-03-29T01:00Z"),
    ("Europe/Berlin", "2026-10-25T01:00Z"),
    ("Australia/Adelaide", "2026-04-04T16:30Z"),
    ("Australia/Adelaide", "2026-10-03T16:30Z"),
    ("America/Santiago", "2026-09-06T04:00Z"),
)
HANDLES = ("m1", "m2")


def _rows(conn):
    return [tuple(row) for row in conn.execute("SELECT * FROM performance_snapshots ORDER BY id")]


def _store(conn, members, zone, events, start, end):
    window = Window(since=start, until=end)
    commits = [
        dict(handle=handle, at=at, files=[])
        for handle, at in events if start <= at < end
    ]
    read = SimpleNamespace(
        handles=HANDLES, commits=commits, coauthored=[], merged=[], open=[],
        reviews=[], rework=[], touches=[],
    )
    store_window(conn, members, window, end, zone, 24, read, None)
    conn.commit()


def _check_spans(conn, member_id, first, last, zone):
    cursor = first
    for row in conn.execute(
        """SELECT window_start, window_end, date FROM performance_snapshots
           WHERE member_id = ? ORDER BY window_start""",
        (member_id,),
    ):
        start = datetime.fromisoformat(row["window_start"])
        end = datetime.fromisoformat(row["window_end"])
        assert start == cursor < end <= last
        while cursor < end:
            assert cursor.astimezone(zone).date().isoformat() == row["date"]
            cursor += MINUTE
        assert cursor == end
    assert cursor == last


def _history(db, zone, events, windows):
    first = min(start for start, _ in windows)
    last = max(end for _, end in windows)
    days = sorted({
        (first + n * MINUTE).astimezone(zone).date().isoformat()
        for n in range((last - first) // MINUTE)
    })
    members = [
        {"id": i, "name": name, SOURCES[0]: name}
        for i, name in enumerate(HANDLES, 1)
    ]
    with (
        patch.object(config, "CONFIG_PATH", db.parent / "config.yaml"),
        patch.object(report, "DB_PATH", db),
        patch.object(audit, "HISTORY_DIR", db.parent / "history"),
        patch.object(clock, "now", return_value=last),
        closing(init_db(db)) as conn,
    ):
        config.CONFIG_PATH.write_text(json.dumps({"timezone": zone.key}))
        conn.execute("INSERT INTO teams(name) VALUES ('group-a')")
        conn.executemany(f"INSERT INTO members(name, {SOURCES[0]}) VALUES (?, ?)",
                         [(name, name) for name in HANDLES])
        conn.executemany("INSERT INTO team_members(team_id, member_id) VALUES (1, ?)",
                         [(m["id"],) for m in members])
        conn.commit()

        written = set()
        for start, end in windows:
            before = _rows(conn)
            _store(conn, members, zone, events, start, end)
            after = _rows(conn)
            assert after[:len(before)] == before
            if (start, end) in written:
                assert after == before
            written.add((start, end))

        daily = {}
        for day in days:
            data = _capture_json([
                "report", "team", "--team", "group-a", "--from", day, "--to", day,
            ])
            daily[day] = (data["total_commits"], data["avg_score"])
            counts = Counter(
                name for name, at in events
                if first <= at < last and at.astimezone(zone).date().isoformat() == day
            )
            assert data["total_commits"] == sum(counts.values()), day
            assert {m["member"] for m in data["members"]} == set(HANDLES)
            for member in data["members"]:
                count = counts[member["member"]]
                assert member["commits"] == count
                assert member["snapshots"] == 1
                # These histories contain only commits, all below the daily cap.
                assert member["avg_score"] == count
            assert data["avg_score"] == sum(counts.values()) / len(HANDLES)
        for member in members:
            _check_spans(conn, member["id"], first, last, zone)
        return daily


def test_midnight_rollback(tmp_path):
    zone = ZoneInfo("America/Goose_Bay")
    start = datetime.fromisoformat("2010-11-07T02:30Z")
    change = datetime.fromisoformat("2010-11-07T03:01Z")
    end = datetime.fromisoformat("2010-11-07T04:00Z")
    events = [("m1", datetime.fromisoformat("2010-11-07T03:30Z"))]
    # One minute into November 7 the clock returns to November 6 at 23:01.
    split = [(start, change), (change, end)]
    expected = {"2010-11-06": (1, 0.5), "2010-11-07": (0, 0)}
    assert _history(tmp_path / "split.db", zone, events, split) == expected
    retry = [(change, end), (start, end), (start, end)]
    assert _history(tmp_path / "retry.db", zone, events, retry) == expected


@pytest.mark.parametrize("seed", range(1, 11))
def test_daily_reports_across_clock_changes(tmp_path, seed):
    name, stamp = CHANGES[(seed - 1) % len(CHANGES)]
    zone = ZoneInfo(name)
    change = datetime.fromisoformat(stamp)
    rng = random.Random(seed)
    offsets = [-360, -30, -1, 0, 30, 1619, 1620]
    offsets.extend(rng.sample(range(31, 1619), 16))
    events = [("m1", change + n * MINUTE) for n in offsets]
    events.extend(("m2", change + n * MINUTE) for n in range(-12, 12))
    start, end = change - 360 * MINUTE, change + 1620 * MINUTE
    whole = _history(tmp_path / "whole.db", zone, events, [(start, end)])
    split = [(start, change), (change, end)]
    assert _history(tmp_path / "split.db", zone, events, split) == whole


def test_repeated_and_overlapping_writes(tmp_path):
    zone = ZoneInfo("America/Chicago")
    change = datetime.fromisoformat("2026-11-01T07:00Z")
    start, end = change - 30 * MINUTE, change + 30 * MINUTE
    events = [("m1", change + n * MINUTE) for n in (-30, -10, -1, 0, 10)]
    # The overlap begins at 01:50 before the clock returns to 01:00.
    before = (start, change)
    overlap = (change - 10 * MINUTE, end)
    windows = [before, before, overlap, overlap]
    assert _history(tmp_path / "overlap.db", zone, events, windows) == {"2026-11-01": (5, 2.5)}

"""Exercise overlapping historical windows against an independent UTC hour ledger."""
import json
import random
from collections import Counter
from concurrent import futures
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from threading import current_thread
from time import monotonic
from typing import get_type_hints
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from ascend import audit, cli, clock, config, db
from ascend.commands import report, sync
from ascend.integrations import window_snapshot
from ascend.snapshot_days import READINGS
from ascend.sync_windows import SOURCES

from .sync_watermark_support import DAY, HOUR, utc

ODDS = {
    "one": 12, "week": 12, "member": 12, "repeat": 10, "next": 12,
    "partial": 12, "invalid": 5, "failed": 6, "incomplete": 6,
    "interrupt": 6, "pair": 3, "older": 4,
}
READERS = [f"{source}_read" for source in SOURCES[:2]]
History, Issues = [get_type_hints(getattr(sync.sources, key))["return"] for key in READERS]
STARTS = [("UTC", 12, 4), ("America/Chicago", 3, 9), ("America/Chicago", 11, 2)]


def actions(seed: int, steps: int):
    rng = random.Random(seed)
    last = ("one", 1, 0)
    for kind in rng.choices(list(ODDS), weights=list(ODDS.values()), k=steps):
        if kind == "repeat":
            yield (kind, *last[1:])
            continue
        member = rng.choice((1, 2)) if kind in ("partial", "member") else int(kind == "pair")
        size = {"one": 1, "week": 7, "pair": 1, "older": 14, "next": 0}.get(kind, rng.randint(2, 6))
        if kind == "partial":
            size = rng.choice((3, 18, 36, 53))
        if kind in ("one", "week", "member", "older", "pair"):
            last = (kind, size, member)
        yield kind, size, member


def hours(start: datetime, end: datetime) -> list[datetime]:
    assert start <= end and not (end - start) % HOUR
    return [start + i * HOUR for i in range((end - start) // HOUR)]


def invoke(argv: list[str]) -> tuple[int | str | None, str]:
    out = StringIO()
    with redirect_stdout(out), redirect_stderr(StringIO()):
        try:
            code = cli.main(["sync", *argv, "--json"])
        except SystemExit as exc:
            return exc.code, out.getvalue()
    return code or 0, out.getvalue()


def paired(argv: list[str]) -> list[dict]:
    # Capture at the output boundary because redirect_stdout is process-wide.
    outputs = []
    covered = window_snapshot.covered_spans
    caller = current_thread()
    peer = None

    def run():
        assert cli.main(["sync", *argv, "--json"]) in (None, 0)

    def interleave(*args, **kwargs):
        nonlocal peer
        spans = covered(*args, **kwargs)
        if current_thread() is caller and peer is None:
            peer = pool.submit(run)
            # The initial coverage read precedes the write lock. Resume with
            # its stale result only after the peer has committed.
            peer.result()
        return spans

    with patch.object(sync, "render_output", lambda data, **kw: outputs.append(data)), \
            patch.object(window_snapshot, "covered_spans", interleave), \
            futures.ThreadPoolExecutor(max_workers=1) as pool:
        run()
        assert peer is not None
    assert len(outputs) == 2
    return [row for batch in outputs for row in batch]


def run_command(kind: str, size: int, member: int, events: set) -> list[dict]:
    partial = kind == "partial"
    argv = ["snapshot", "--hours"] if partial else ["backfill", "--days"]
    argv.append("bad" if kind == "invalid" else str(size))
    if member:
        argv.extend(["--member", str(member)])
    status = kind if kind in ("failed", "incomplete") else "complete"

    def history(run, window):
        commits = [dict(handle=f"unit-{m}", at=t, files=[]) for m, t in events
                   if window.since <= t < window.until]
        return History(window=window, status=status, handles=["unit-1", "unit-2"], commits=commits)

    store = window_snapshot.store_window

    def interrupt(conn, *args, **kwargs):
        # Simulate process teardown after the inserts but before the command commits.
        with closing(conn):
            store(conn, *args, **kwargs)
            raise KeyboardInterrupt

    with ExitStack() as stack:
        stack.enter_context(patch.object(sync.sources, READERS[0], history))
        issues = Issues(status="failed") if kind == "issues_failed" else Issues()
        stack.enter_context(patch.object(sync.sources, READERS[1], lambda *_: issues))
        if kind == "pair":
            return paired(argv)
        if kind == "interrupt":
            stack.enter_context(patch.object(window_snapshot, "store_window", interrupt))
            with pytest.raises(KeyboardInterrupt):
                invoke(argv)
            return []
        code, output = invoke(argv)
    if kind == "invalid":
        assert code == 2
        return []
    assert code == int(status != "complete" or kind == "issues_failed")
    items = json.loads(output)
    if partial:
        return [dict(row, member_id=item["member_id"]) for item in items for row in item["rows"]]
    return items


def rows(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM performance_snapshots ORDER BY id")]


def marks(conn):
    return list(conn.execute("SELECT * FROM sync_watermarks ORDER BY source"))


def state(seed: int, home: Path, stack: ExitStack):
    zone, month, day = STARTS[seed % len(STARTS)]
    tz = ZoneInfo(zone)
    today = datetime(2026, month, day, tzinfo=tz)
    home.mkdir()
    path = home / "store.db"
    (home / "config.yaml").write_text(json.dumps({"timezone": zone}))
    stack.enter_context(patch.object(config, "CONFIG_PATH", home / "config.yaml"))
    stack.enter_context(patch.object(sync, "DB_PATH", path))
    stack.enter_context(patch.object(audit, "HISTORY_DIR", home))
    conn = stack.enter_context(closing(db.init_db(path)))
    conn.executemany(f"INSERT INTO members (name, {SOURCES[0]}) VALUES (?, ?)",
                     [("unit-1", "unit-1"), ("unit-2", "unit-2")])
    mark = (today - 5 * DAY).astimezone(UTC).isoformat()
    conn.executemany("INSERT INTO sync_watermarks(source, watermark) VALUES (?, ?)",
                     [(source, mark) for source in SOURCES])
    # A pre-window backfill covers its UTC day. A manual row covers nothing.
    legacy = (today - 3 * DAY).replace(tzinfo=UTC)
    for source in ("sync", "manual"):
        conn.execute("""INSERT INTO performance_snapshots
                        (member_id,date,source,metrics,score,created_at) VALUES (2,?,?,?,0,?)""",
                     ((legacy if source == "sync" else legacy + DAY).date().isoformat(),
                      source, '{"commits_count":0}', today.date().isoformat()))
    conn.commit()
    watermark = marks(conn)
    saved = rows(conn)
    seen = {(2, t) for t in hours(legacy, legacy + DAY)}
    totals = Counter({(2, row["date"]): 0 for row in saved})
    events = set()
    for offset in range(-15, 52):
        midnight = today + offset * DAY
        events.add((1, midnight.astimezone(UTC)))
        if offset % 2:
            events.add((2, (midnight + 23 * HOUR).astimezone(UTC)))

    def step(action):
        nonlocal today, saved
        kind, size, member = action
        if kind == "next":
            today += DAY
        now = (today + 12 * HOUR).astimezone(UTC)
        with patch.object(clock, "now", lambda: now):
            output = [] if kind == "next" else run_command(*action, events)
        after = rows(conn)
        assert after[:len(saved)] == saved, "history changed"
        assert marks(conn) == watermark, "watermark changed"
        added = after[len(saved):]
        want = set()
        if kind not in ("invalid", "failed", "incomplete", "interrupt", "issues_failed", "next"):
            end = today.astimezone(UTC)
            start = (today - size * DAY).astimezone(UTC)
            if kind == "partial":
                start, end = now - size * HOUR, now
            want = {(m, t) for m in ([member] if member else [1, 2])
                    for t in hours(start, end)} - seen

        actual = Counter()
        for row in added:
            m, date = row["member_id"], row["date"]
            assert row["source"] == "sync", "source"
            start, end = map(utc, (row["window_start"], row["window_end"]))
            assert start < end and start == start.replace(minute=0, second=0, microsecond=0), "span"
            slots = [(m, t) for t in hours(start, end)]
            assert all(t.astimezone(tz).date().isoformat() == date for _, t in slots), "day"
            actual.update(slots)
            count = len(events.intersection(slots))
            metrics = json.loads(row["metrics"])
            assert metrics["commits_count"] == row["score"] == count, "events"
            if kind != "partial":
                assert not set(READINGS).intersection(metrics), "current readings"
        expected_rows = 0
        for m, t in want:
            date = t.astimezone(tz).date()
            totals[m, date.isoformat()] += int((m, t) in events)
            if (m, t - HOUR) not in want or (t - HOUR).astimezone(tz).date() != date:
                expected_rows += 1

        def signature(row):
            metrics = row["metrics"]
            if isinstance(metrics, str):
                metrics = json.loads(metrics)
            return (row["member_id"], row["date"], row["window_start"], row["window_end"],
                    row["score"], json.dumps(metrics, sort_keys=True))

        assert Counter(map(signature, output)) == Counter(map(signature, added)), "output"
        listed = [(m, r["date"], r["metrics"]["commits_count"], r["score"])
                  for m in (1, 2) for r in report._get_snapshots(conn, m, "2026", "2027")]
        expected = sorted((m, d, n, n) for (m, d), n in totals.items())
        assert actual == Counter(want), (action, len(want), actual.total(), listed, expected)
        assert len(added) == expected_rows
        assert listed == expected
        seen.update(want)
        saved = after

    return step


def test_overlapping_backfills(tmp_path: Path) -> None:
    start = monotonic()
    parser = cli._build_parser()
    with patch.object(cli, "_build_parser", lambda: parser):
        for seed in range(10):
            with ExitStack() as stack:
                step = state(seed, tmp_path / str(seed), stack)
                for action in actions(seed, 50):
                    step(action)
    assert monotonic() - start < 30


@pytest.mark.parametrize("kind", ["one", "pair"])
def test_backfill_without_worker_deadlines(tmp_path: Path, kind: str) -> None:
    deadlines = []
    wait = futures.wait
    result = futures.Future.result

    def observe_wait(workers, timeout=None):
        if timeout is not None:
            deadlines.append(timeout)
        return wait(workers, timeout)

    def observe_result(future, timeout=None):
        if timeout is not None:
            deadlines.append(timeout)
        return result(future, timeout)

    with ExitStack() as stack:
        step = state(2, tmp_path / kind, stack)
        with patch.object(futures, "wait", observe_wait), \
                patch.object(futures.Future, "result", observe_result):
            step((kind, 1, 1))
    assert deadlines == []


def test_concurrent_backfills(tmp_path: Path) -> None:
    """Both calls target the same uncovered 25-hour day with one event."""
    with ExitStack() as stack:
        step = state(2, tmp_path / "pair", stack)
        step(("pair", 1, 1))


@pytest.mark.parametrize("kind", ["invalid", "failed", "incomplete", "issues_failed", "interrupt"])
def test_backfill_preserves_history(tmp_path: Path, kind: str) -> None:
    with ExitStack() as stack:
        step = state(0, tmp_path / kind, stack)
        step(("one", 1, 0))
        step(("repeat", 1, 0))
        step((kind, 7, 0))
        step(("week", 7, 0))

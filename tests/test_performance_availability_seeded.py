"""Seeded performance reports over synthetic manual snapshots with gaps."""

import json
import random
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ascend import cli, clock, config
from ascend.db import init_db
from ascend.models.member import PerformanceSnapshot
from ascend.sync_windows import SOURCES
from tests.test_reports import _capture, _capture_json, isolated_home as isolated_home
from tests.test_sync_watermark_backfill import rows

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
MEMBERS = (1, 2, 3)
TEAM = (1, 2)
CODE, ISSUES = SOURCES[:2]
EVENTS = {
    CODE: ("commits_count", "prs_merged", "reviews_given", "coauthored_commits"),
    ISSUES: ("issues_completed",),
}
READINGS = {CODE: "prs_opened", ISSUES: "issues_in_progress"}
STATES = ("unavailable", "unknown", "skipped", "observed")
WEIGHTS = dict(commits_count=1, prs_merged=5, reviews_given=2, coauthored_commits=1,
               issues_completed=5, prs_opened=3, issues_in_progress=2)
WRITES = {
    "zero": 8, "work": 11, "events": 7, "unavailable": 7, "skipped": 7,
    "legacy": 6, "unscored": 4, "omitted": 5, "null": 5,
}
ODDS = {
    **WRITES, "flag": 4, "member": 7, "team": 4, "all": 4, "text": 6,
    "bad": 4, "repeat": 5, "rollback": 6,
}
REPORT = ["report", "performance"]


@pytest.fixture
def conn(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    monkeypatch.setattr(clock, "now", lambda: NOW)
    settings = config.AscendConfig(timezone="UTC")
    monkeypatch.setattr(config, "load_config", lambda: settings)
    parser = cli._build_parser()
    monkeypatch.setattr(cli, "_build_parser", lambda: parser)
    with closing(init_db(isolated_home / "ascend.db")) as db:
        db.execute("INSERT INTO teams (name) VALUES ('unit-1')")
        db.executemany("INSERT INTO members (id, name) VALUES (?, ?)",
                       [(m, f"m-{m}") for m in MEMBERS])
        db.executemany("INSERT INTO team_members (team_id, member_id) VALUES (1, ?)",
                       [(m,) for m in TEAM])
        db.commit()
        yield db


def _day(age):
    return (NOW.date() - timedelta(days=age)).isoformat()


def _score(metrics):
    return min(100, sum(weight * (metrics.get(k) or 0) for k, weight in WEIGHTS.items()))


def _insert(conn, kind, member=1, age=0, n=0, event="commits_count"):
    states = {CODE: "observed", ISSUES: "observed"}
    metrics = dict(commits_count=n, prs_merged=n % 3, reviews_given=n % 5,
                   coauthored_commits=n % 2, issues_completed=n % 4, source_availability=states)
    if kind != "events":
        metrics.update(prs_opened=n % 4, issues_in_progress=n % 3)
    if kind in ("unavailable", "null"):
        source = next(s for s, keys in EVENTS.items() if event in keys)
        states[source] = "unavailable"
        metrics.update(dict.fromkeys((*EVENTS[source], READINGS[source]), 0))
    if kind == "skipped":
        states[ISSUES] = "skipped"
        metrics.update(issues_completed=0, issues_in_progress=0)
    if kind == "null":
        metrics[event] = None
    if kind == "omitted":
        del metrics[event]
    score = None if kind in ("unscored", "omitted", "null") else _score(metrics)
    if kind == "legacy":
        metrics, score = {"prs_merged": n}, 34
    row = PerformanceSnapshot(member_id=member, date=_day(age), source="manual",
                              metrics=metrics, score=score)
    conn.execute(
        """INSERT INTO performance_snapshots (member_id, date, source, metrics, score)
           VALUES (?, ?, ?, ?, ?)""",
        (row.member_id, row.date, row.source, json.dumps(row.metrics), row.score),
    )
    return row


def _state(metrics, source):
    state = metrics.get("source_availability", {}).get(source, "unknown")
    if state == "observed" and any(metrics.get(k) is None for k in EVENTS[source]):
        return "unknown"
    return state


def _expected(history, member, oldest, newest, flag):
    """Judge each slice before adding events or choosing the last reading of a day."""
    days = defaultdict(list)
    for row in history:
        if row.member_id == member and oldest <= row.date <= newest:
            days[row.date].append(row)

    coverage = {source: dict.fromkeys(STATES, 0) for source in EVENTS}
    daily = {date: {} for date in days}
    totals = {}
    for source, keys in EVENTS.items():
        reading = READINGS[source]
        for date, batch in days.items():
            state = min((_state(r.metrics, source) for r in batch), key=STATES.index)
            coverage[source][state] += 1
            if state == "observed":
                for key in keys:
                    daily[date][key] = sum(r.metrics[key] for r in batch)
                daily[date][reading] = next((r.metrics[reading] for r in reversed(batch)
                                             if r.metrics.get(reading) is not None), None)
        if not days or coverage[source]["observed"] != len(days):
            totals.update(dict.fromkeys((*keys, reading)))
        else:
            for key in keys:
                totals[key] = sum(d[key] for d in daily.values())
            totals[reading] = max((d[reading] for d in daily.values()
                                   if d[reading] is not None), default=None)

    avg = velocity = momentum = None
    status = "Unknown" if days else "No Data"
    if days and all(c["observed"] == len(days) for c in coverage.values()):
        scores = {d: batch[0].score if len(batch) == 1 else _score(daily[d])
                  for d, batch in days.items()}
        if None not in scores.values():
            avg = round(sum(scores.values()) / len(days), 1)
            recent = sum(s for d, s in scores.items() if d >= _day(28))
            velocity = round(recent / 4, 1)
            momentum = recent - sum(s for d, s in scores.items() if _day(56) <= d < _day(28))
            week = [s for d, s in scores.items() if d >= _day(7)]
            level = sum(week) / len(week) if week else 0
            status = "Active" if level >= 15 else "On Track" if level >= 5 else "Quiet"
    return dict(member=f"m-{member}", member_id=member, flags=[flag] if flag else [],
                period={"from": oldest, "to": newest}, snapshots_count=len(days),
                source_availability=coverage, metrics=totals, avg_score=avg,
                velocity=velocity, momentum=momentum, status=flag.upper() if flag else status)


def _check_text(output, report):
    lines = output.splitlines()
    assert f"## {report['member']}" in lines
    assert f"**Status:** {report['status']}" in lines
    for source, counts in report["source_availability"].items():
        summary = ", ".join(f"{k}: {v}" for k, v in counts.items())
        assert f"- {source} snapshot availability: {summary}" in lines
    labels = {
        "commits_count": "Commits", "prs_opened": "PRs opened", "prs_merged": "PRs merged",
        "issues_completed": "Issues completed", "issues_in_progress": "Issues in progress",
        "reviews_given": "Reviews given on others' PRs (multiplication)",
        "coauthored_commits": "Co-authored commits on others' work (multiplication)",
        "avg_score": "Avg activity index", "velocity": "Velocity (weekly)",
        "momentum": "Momentum (4w delta)", "snapshots_count": "Snapshots",
    }
    fields = report | report["metrics"]
    for key, label in labels.items():
        prefix = f"- {label}: "
        value, = [line[len(prefix):] for line in lines if line.startswith(prefix)]
        assert (None if value == "Unknown" else float(value)) == fields[key], key


def _read(conn, history, flags, kind, member, age, n):
    if kind == "bad":
        option = "--member" if n % 2 else "--team"
        error = _capture_json([*REPORT, option, "absent"])
        assert error["error"] and "metrics" not in error
        return
    members = (member,)
    argv = [*REPORT, "--member", str(member) if n % 2 else f"m-{member}"]
    if kind == "team":
        argv, members = [*REPORT, "--team", "unit-1"], TEAM
    if kind == "all":
        argv, members = REPORT.copy(), MEMBERS
    newest = _day(age) if kind in WRITES or kind == "rollback" else _day(0)
    if kind == "member" and n == 0:
        age = 30
    else:
        argv += ["--from", _day(age), "--to", newest]
    data = _capture_json(argv)
    if kind == "rollback":
        _insert(conn, "unavailable", member, age, n)
        try:
            assert _capture_json(argv) == data
        finally:
            conn.rollback()
    if kind in ("rollback", "repeat"):
        assert _capture_json(argv) == data
    if kind == "text":
        _check_text(_capture(argv), data)
    assert isinstance(data, list) == (len(members) > 1)
    results = sorted(data, key=lambda r: r["member_id"]) if isinstance(data, list) else [data]
    for result, m in zip(results, members, strict=True):
        expected = _expected(history, m, _day(age), newest, flags.get(m))
        for key, value in expected.items():
            assert result[key] == value, key


@pytest.mark.parametrize("seed", range(1, 11))
def test_performance_sequence(conn: sqlite3.Connection, seed: int) -> None:
    rng = random.Random(seed)
    history, flags, failures = [], {}, []
    for step in range(1, 51):
        kind = rng.choices(tuple(ODDS), weights=tuple(ODDS.values()))[0]
        member = rng.choice(MEMBERS)
        age = rng.choice((0, 0, 0, 1, 1, 7, 28, 29, 56, 57))
        n = rng.choice((0, 1, 2, 5, 16, 80))
        if kind in ("zero", "omitted", "null"):
            n = 0
        if kind in WRITES:
            history.append(_insert(conn, kind, member, age, n))
            conn.commit()
        elif kind == "flag":
            conn.execute("DELETE FROM member_flags WHERE member_id = ?", (member,))
            flag = flags[member] = (None, "pto", "pip")[n % 3]
            if flag:
                conn.execute("INSERT INTO member_flags (member_id, flag) VALUES (?, ?)",
                             (member, flag))
            conn.commit()
        before = rows(conn)
        try:
            _read(conn, history, flags, kind, member, age, n)
            assert rows(conn) == before
        except (AssertionError, TypeError) as exc:
            failures.append(f"seed={seed} step={step} {kind} member={member} age={age}: {exc}")
            # Keep a broken day from masking later draws in this seed.
            conn.execute("DELETE FROM performance_snapshots")
            conn.execute("DELETE FROM member_flags")
            conn.commit()
            history.clear()
            flags.clear()
    assert not failures, "\n".join(failures)


def _check_gap(conn, event, state, order):
    first, last = order
    row = _insert(conn, first, event=event)
    conn.commit()
    _read(conn, [row], {}, first, 1, 0, 0)
    _insert(conn, last, event=event)
    conn.commit()
    argv = [*REPORT, "--member", "1", "--from", _day(0), "--to", _day(0)]
    before = rows(conn)
    data = _capture_json(argv)
    assert data["snapshots_count"] == 1
    for source, keys in EVENTS.items():
        counts = data["source_availability"][source]
        assert counts[state if event in keys else "observed"] == 1
        assert sum(counts.values()) == 1
        for key in (*keys, READINGS[source]):
            assert data["metrics"][key] == (None if event in keys else 0), key
    assert data["status"] == "Unknown"
    for key in ("avg_score", "velocity", "momentum"):
        assert data[key] is None
    _check_text(_capture(argv), data)
    assert rows(conn) == before


@pytest.mark.parametrize("event", EVENTS[CODE] + EVENTS[ISSUES])
@pytest.mark.parametrize("order", [("omitted", "zero"), ("zero", "omitted")], ids=["first", "last"])
def test_omitted_event_stays_unknown(conn: sqlite3.Connection, event: str, order: tuple) -> None:
    _check_gap(conn, event, "unknown", order)


@pytest.mark.parametrize("event", EVENTS[CODE] + EVENTS[ISSUES])
@pytest.mark.parametrize("order", [("null", "zero"), ("zero", "null")], ids=["first", "last"])
def test_unavailable_null_and_zero(conn: sqlite3.Connection, event: str, order: tuple) -> None:
    _check_gap(conn, event, "unavailable", order)


@pytest.mark.parametrize("kind", ["legacy", "skipped", "unavailable", "unscored", "events"])
def test_missing_activity_or_optional_readings(conn: sqlite3.Connection, kind: str) -> None:
    history = [_insert(conn, kind, n=5)]
    conn.commit()
    _read(conn, history, {}, kind, 1, 0, 5)


def test_filtered_reads_and_rollback_preserve_activity(conn: sqlite3.Connection) -> None:
    history = [
        _insert(conn, "unavailable", age=2, n=2), _insert(conn, "events", age=1, n=5),
        _insert(conn, "events", age=1, n=1), _insert(conn, "skipped", n=2),
    ]
    conn.commit()
    before = rows(conn)
    _read(conn, history, {}, "rollback", 1, 1, 2)
    _read(conn, history, {}, "repeat", 1, 2, 2)
    assert rows(conn) == before

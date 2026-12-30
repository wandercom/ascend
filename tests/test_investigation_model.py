"""Seeded checks for §9 misfire audits across investigation retries."""

from __future__ import annotations

import random
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from time import monotonic

import pytest

from ascend.db import get_connection
from ascend.analysis import investigation as inv
from ascend.worktime import iso_utc

ODDS = {
    "flag": 28,
    "misfire": 10,
    "context": 8,
    "performance": 7,
    "retry": 8,
    "bad_verdict": 5,
    "missing": 4,
    "interrupt": 5,
    "overlap": 5,
    "reopen": 4,
    "ensure": 3,
    "day": 4,
    "next_day": 3,
    "iso": 6,
}
assert sum(ODDS.values()) == 100
DIMENSIONS = ("repeated_failures", "slow_cycle", "low_output")
VERDICTS = ("misfire", "context", "performance")


def generate(seed, count):
    rng = random.Random(seed)
    for _ in range(count):
        kind = rng.choices(list(ODDS), weights=list(ODDS.values()))[0]
        yield kind, rng.randrange(6)


def expected(flags, notes, since):
    # One observation per flag. Retries always have the original verdict.
    cutoff = datetime.fromisoformat(since) if since else None
    if cutoff and cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)
    groups = defaultdict(list)
    for fid, verdict in dict(notes).items():
        _, dim, created = flags[fid]
        if cutoff is None or created >= cutoff:
            groups[dim].append(verdict)

    dimensions = {}
    demote = []
    for dim, verdicts in sorted(groups.items()):
        n = len(verdicts)
        m = verdicts.count("misfire")
        above = 10 * m > 3 * n
        if above:
            demote.append(dim)
        dimensions[dim] = {
            "investigated": n,
            "misfires": m,
            "misfire_rate": m / n,
            "exceeds_threshold": above,
            "recommendation": "demote_to_investigation_only" if above else "keep",
        }
    total = sum(map(len, groups.values()))
    misses = sum(values.count("misfire") for values in groups.values())
    return {
        "since": since,
        "threshold": 0.30,
        "dimensions": dimensions,
        "overall": {
            "investigated": total,
            "misfires": misses,
            "misfire_rate": misses / total if total else 0.0,
            "dimensions_to_demote": demote,
        },
    }


def investigate(conn, fid, verdict):
    return inv.record_investigation(
        conn,
        flag_id=fid,
        why="small sample",
        comparison_valid=False,
        what_would_change="more observations",
        verdict=verdict,
        investigated_by=None,
    )


def write(conn, reader, fid, verdict, kind):
    # Pause the real write between INSERT and UPDATE. The other connection
    # must see the previous complete state. Propagate checks outside callbacks.
    paused = []
    before = inv.misfire_audit(reader)

    def trace(sql):
        if sql.lstrip().startswith("UPDATE flags"):
            paused.append(inv.misfire_audit(reader))
            if kind == "interrupt":
                conn.interrupt()

    if kind in ("overlap", "interrupt"):
        conn.set_trace_callback(trace)
    try:
        if kind == "interrupt":
            with pytest.raises(sqlite3.OperationalError) as exc:
                investigate(conn, fid, verdict)
            assert exc.value.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
            conn.rollback()
        else:
            iid = investigate(conn, fid, verdict)
            assert isinstance(iid, int)
    finally:
        conn.set_trace_callback(None)
    if kind in ("overlap", "interrupt"):
        assert paused == [before]


def verify(reader, flags, notes):
    resolved = dict(notes)
    saved = reader.execute(
        "SELECT id, member_id, dimension, status, created_at FROM flags ORDER BY id"
    )
    assert [tuple(row) for row in saved] == [
        (
            fid,
            member,
            dim,
            "investigated" if fid in resolved else "open",
            created.strftime("%Y-%m-%d %H:%M:%S"),
        )
        for fid, (member, dim, created) in flags.items()
    ]
    rows = reader.execute("SELECT flag_id, verdict FROM investigations ORDER BY id")
    assert [tuple(row) for row in rows] == notes
    for member in (None, 1, 2):
        listing = inv.open_flags(reader, member_id=member)
        assert [(r["id"], r["dimension"]) for r in listing] == [
            (fid, dim)
            for fid, (mid, dim, _) in flags.items()
            if fid not in resolved and member in (None, mid)
        ]
    reader.execute("BEGIN IMMEDIATE")
    reader.rollback()


def run_seed(path, seed):
    flags = {}
    notes = []
    failures = []
    conn = get_connection(path)
    inv.ensure_tables(conn)
    try:
        with closing(get_connection(path)) as reader:
            for step, action in enumerate(generate(seed, 50), 1):
                kind, pick = action
                since = None
                if kind == "flag":
                    member = 1 + pick % 2
                    dim = DIMENSIONS[pick // 2]
                    fid = inv.record_flag(conn, member_id=member, dimension=dim)
                    assert isinstance(fid, int) and fid not in flags
                    stamp = reader.execute(
                        "SELECT created_at FROM flags WHERE id = ?", (fid,)
                    ).fetchone()[0]
                    created = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
                    flags[fid] = member, dim, created
                elif kind == "reopen":
                    conn.close()
                    conn = get_connection(path)
                elif kind == "ensure":
                    inv.ensure_tables(conn)
                elif kind in ("day", "next_day", "iso"):
                    first = min(
                        (f[2] for f in flags.values()),
                        default=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    )
                    if kind == "iso":
                        since = iso_utc(first)
                    else:
                        day = first.date() + timedelta(days=int(kind == "next_day"))
                        since = day.isoformat()
                else:
                    pending = sorted(flags.keys() - dict(notes).keys())
                    fid = pending[pick % len(pending)] if pending else -1
                    verdict = kind if kind in VERDICTS else VERDICTS[pick % 3]
                    if kind == "retry" and notes:
                        fid, verdict = notes[pick % len(notes)]
                    elif kind in ("missing", "retry"):
                        fid = -1
                    elif kind == "bad_verdict":
                        fid = next(iter(flags), -1)
                        verdict = "unknown"
                    if fid == -1 or kind == "bad_verdict":
                        with pytest.raises(ValueError):
                            investigate(conn, fid, verdict)
                    else:
                        write(conn, reader, fid, verdict, kind)
                        if kind != "interrupt":
                            notes.append((fid, verdict))

                assert not conn.in_transaction
                verify(reader, flags, notes)
                full = inv.misfire_audit(reader)
                assert inv.misfire_audit(reader) == full
                if full != expected(flags, notes, None):
                    failures.append((seed, step, "full"))
                if since and inv.misfire_audit(reader, since=since) != expected(
                    flags, notes, since
                ):
                    failures.append((seed, step, kind))
    finally:
        conn.close()
    return failures


def test_seeded_investigation_audits(tmp_path):
    start = monotonic()
    failures = []
    for seed in range(1, 11):
        failures.extend(run_seed(tmp_path / f"audit-{seed}.db", seed))
    assert monotonic() - start < 30
    assert not failures, failures[:10]


@pytest.fixture()
def conn(tmp_path):
    with closing(get_connection(tmp_path / "ascend_test.db")) as connection:
        inv.ensure_tables(connection)
        yield connection


def test_identical_retry_counts_one_flag(conn):
    fid = inv.record_flag(conn, member_id=1, dimension="repeated_failures")
    investigate(conn, fid, "misfire")
    investigate(conn, fid, "misfire")
    audit = inv.misfire_audit(conn)
    assert audit["overall"]["investigated"] == 1
    assert audit["overall"]["misfires"] == 1


def test_retry_preserves_rate_and_recommendation(conn):
    dim = "repeated_failures"
    fid = inv.record_flag(conn, member_id=1, dimension=dim)
    investigate(conn, fid, "misfire")
    for _ in range(3):
        other = inv.record_flag(conn, member_id=1, dimension=dim)
        investigate(conn, other, "context")
    before = inv.misfire_audit(conn)
    assert before["dimensions"][dim]["misfire_rate"] == 0.25
    assert before["dimensions"][dim]["recommendation"] == "keep"
    investigate(conn, fid, "misfire")
    assert inv.misfire_audit(conn) == before


def test_iso_cutoff_includes_exact_flag_timestamp(conn):
    fid = inv.record_flag(conn, member_id=1, dimension="repeated_failures")
    investigate(conn, fid, "misfire")
    stamp = conn.execute(
        "SELECT created_at FROM flags WHERE id = ?", (fid,)
    ).fetchone()[0]
    instant = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
    stored = inv.misfire_audit(conn, since=stamp)
    assert stored["overall"]["investigated"] == 1
    since = iso_utc(instant)
    assert inv.misfire_audit(conn, since=since) == dict(stored, since=since)
    later = iso_utc(instant + timedelta(seconds=1))
    assert inv.misfire_audit(conn, since=later)["overall"]["investigated"] == 0


def test_unknown_verdict_leaves_flag_open(conn):
    fid = inv.record_flag(conn, member_id=1, dimension="slow_cycle")
    before = inv.open_flags(conn)
    with pytest.raises(ValueError):
        investigate(conn, fid, "unknown")
    assert not conn.in_transaction
    assert inv.open_flags(conn) == before
    assert conn.execute("SELECT * FROM investigations").fetchall() == []


def test_missing_flag_rejects_investigation(conn):
    with pytest.raises(ValueError):
        investigate(conn, -1, "context")
    assert not conn.in_transaction
    verify(conn, {}, [])


@pytest.mark.parametrize("kind", ["interrupt", "overlap"])
def test_reader_sees_only_committed_investigations(conn, tmp_path, kind):
    fid = inv.record_flag(conn, member_id=1, dimension="slow_cycle")
    with closing(get_connection(tmp_path / "ascend_test.db")) as reader:
        before = inv.open_flags(reader)
        write(conn, reader, fid, "misfire", kind)
        assert not conn.in_transaction
        assert inv.open_flags(reader) == (before if kind == "interrupt" else [])
        count = 0 if kind == "interrupt" else 1
        rows = reader.execute("SELECT COUNT(*) FROM investigations")
        assert rows.fetchone()[0] == count
        assert inv.misfire_audit(reader)["overall"]["investigated"] == count

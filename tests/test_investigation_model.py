"""Misfire audits and open flags against an independent investigation history."""

from __future__ import annotations

import random
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from ascend.analysis import investigation as inv
from ascend.db import get_connection
from tests.test_investigation import conn as conn


@pytest.fixture()
def reader(conn: sqlite3.Connection, tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn.execute("PRAGMA busy_timeout=0")
    with closing(get_connection(tmp_path / "ascend_test.db")) as connection:
        connection.execute("PRAGMA busy_timeout=0")
        yield connection


def _investigate(conn: sqlite3.Connection, flag_id: int, verdict: str) -> int:
    return inv.record_investigation(
        conn,
        flag_id=flag_id,
        why="short window",
        comparison_valid=True,
        what_would_change="more observations",
        verdict=verdict,
        investigated_by="auditor",
    )


def _history(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    rows = conn.execute("SELECT flag_id, verdict FROM investigations ORDER BY id")
    return [(row["flag_id"], row["verdict"]) for row in rows]


def _totals(investigated: int, misfires: int) -> dict:
    return {
        "investigated": investigated,
        "misfires": misfires,
        "misfire_rate": pytest.approx(misfires / investigated if investigated else 0.0),
    }


def _expected_audit(counts: dict[str, tuple[int, int]], since: str | None = None) -> dict:
    dimensions = {}
    for dimension, (investigated, misfires) in counts.items():
        exceeds = 10 * misfires > 3 * investigated
        dimensions[dimension] = {
            **_totals(investigated, misfires),
            "exceeds_threshold": exceeds,
            "recommendation": "demote_to_investigation_only" if exceeds else "keep",
        }
    demote = sorted(dim for dim, row in dimensions.items() if row["exceeds_threshold"])
    overall = _totals(
        sum(n for n, _ in counts.values()), sum(m for _, m in counts.values())
    )
    return {
        "since": since,
        "threshold": pytest.approx(0.30),
        "dimensions": dimensions,
        "overall": {**overall, "dimensions_to_demote": demote},
    }


def test_repeated_misfire_keeps_amber(conn: sqlite3.Connection) -> None:
    verdicts = ["misfire", "context", "performance", "context"]
    flags = [inv.record_flag(conn, member_id=7, dimension="amber") for _ in verdicts]
    for flag_id, verdict in zip(flags, verdicts, strict=True):
        _investigate(conn, flag_id, verdict)
    _investigate(conn, flags[0], "misfire")

    assert inv.misfire_audit(conn) == _expected_audit({"amber": (4, 1)})
    assert _history(conn) == [*zip(flags, verdicts, strict=True), (flags[0], "misfire")]


def test_repeated_context_still_demotes_teal(conn: sqlite3.Connection) -> None:
    verdicts = ["misfire", "context", "context"]
    flags = [inv.record_flag(conn, member_id=8, dimension="teal") for _ in verdicts]
    for flag_id, verdict in zip(flags, verdicts, strict=True):
        _investigate(conn, flag_id, verdict)
    _investigate(conn, flags[1], "context")

    assert inv.misfire_audit(conn) == _expected_audit({"teal": (3, 1)})
    assert _history(conn) == [*zip(flags, verdicts, strict=True), (flags[1], "context")]


def test_highest_id_wins_without_erasing_history(conn: sqlite3.Connection) -> None:
    coral = inv.record_flag(conn, member_id=7, dimension="coral")
    violet = inv.record_flag(conn, member_id=7, dimension="violet")
    first = _investigate(conn, coral, "misfire")
    second = _investigate(conn, coral, "context")
    _investigate(conn, violet, "misfire")
    # The clock moved backwards between the two coral records.
    with conn:
        conn.executemany(
            "UPDATE investigations SET created_at = ? WHERE id = ?",
            [("2032-05-10 10:00:01", first), ("2032-05-10 10:00:00", second)],
        )

    records = conn.execute("SELECT * FROM investigations ORDER BY id").fetchall()
    assert inv.misfire_audit(conn) == _expected_audit({"coral": (1, 0), "violet": (1, 1)})
    assert conn.execute("SELECT * FROM investigations ORDER BY id").fetchall() == records
    assert _history(conn) == [(coral, "misfire"), (coral, "context"), (violet, "misfire")]


def test_exactly_thirty_percent_keeps_dimension(conn: sqlite3.Connection) -> None:
    for verdict in ["misfire"] * 3 + ["context"] * 7:
        flag_id = inv.record_flag(conn, member_id=7, dimension="amber")
        _investigate(conn, flag_id, verdict)
    assert inv.misfire_audit(conn) == _expected_audit({"amber": (10, 3)})


def _dated_flag(
    conn: sqlite3.Connection, dimension: str, created_at: str, *verdicts: str,
) -> None:
    flag_id = inv.record_flag(conn, member_id=7, dimension=dimension)
    for verdict in verdicts:
        _investigate(conn, flag_id, verdict)
    with conn:
        conn.execute("UPDATE flags SET created_at = ? WHERE id = ?", (created_at, flag_id))
        conn.execute(
            "UPDATE investigations SET created_at = '2032-06-01 12:00:00' WHERE flag_id = ?",
            (flag_id,),
        )


@pytest.mark.parametrize("since", [
    "2032-05-10 10:00:00",
    "2032-05-10T10:00:00",
    "2032-05-10T10:00:00Z",
    "2032-05-10T12:00:00+02:00",
    "2032-05-10T09:59:59.500Z",
])
def test_inclusive_utc_cutoff(conn: sqlite3.Connection, since: str) -> None:
    _dated_flag(conn, "coral", "2032-05-10 09:59:59", "context")
    _dated_flag(conn, "amber", "2032-05-10 10:00:00", "misfire")
    _dated_flag(conn, "teal", "2032-05-10 10:00:01", "performance")

    expected = _expected_audit({"amber": (1, 1), "teal": (1, 0)}, since)
    assert inv.misfire_audit(conn, since=since) == expected


@pytest.mark.parametrize("since, counts", [
    # Just after the misfire, even with precision beyond datetime's six digits.
    ("2032-05-10 10:00:00.0000001", (2, 0)),
    ("2032-05-10T10:00:00.0000001Z", (2, 0)),
    ("20320510T100000.00000000000000000000000000001Z", (2, 0)),
    ("2032-05-10T10:00:00-00:00:00.0000001", (2, 0)),
    # Different spellings of the exact instant of the misfire.
    ("2032-05-10T10:00:00", (3, 1)),
    ("2032-05-10t10:00:00.0000000z", (3, 1)),
    (" 2032-W20-1T12:00+0200 ", (3, 1)),
    ("2032-05-10T11:00:00.0000001+01:00:00.0000001", (3, 1)),
    # Non-ISO cutoffs retain the original SQLite text comparison.
    ("2032-05-10x10:00:00", (1, 0)),
    ("2032-05-10+10:00:00", (1, 0)),
    ("2032-05-10T10:00:00+00:60", (1, 0)),
    ("2032-05", (3, 1)),
    ("10:00:00.0000001", (4, 2)),
    ("", (4, 2)),
])
def test_cutoff_precision_and_separator(
    conn: sqlite3.Connection, since: str, counts: tuple[int, int],
) -> None:
    _dated_flag(conn, "amber", "2032-04-30 23:59:59", "misfire")
    _dated_flag(conn, "amber", "2032-05-10 10:00:00", "misfire")
    _dated_flag(conn, "amber", "2032-05-10 10:00:01", "context")
    _dated_flag(conn, "amber", "2032-05-11 00:00:00", "performance")

    assert inv.misfire_audit(conn, since=since) == _expected_audit({"amber": counts}, since)


def test_submicrosecond_flag_times_across_offsets(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "amber", "2032-05-10 10:00:00.12345669", "misfire")
    _dated_flag(conn, "teal", "2032-05-10T08:00:00.1234567-02:00", "context")
    _dated_flag(conn, "coral", "2032-05-10T10:00:00.12345671Z", "performance")

    since = "2032-05-10T12:00:00,123456700+02:00"
    expected = _expected_audit({"teal": (1, 0), "coral": (1, 0)}, since)
    assert inv.misfire_audit(conn, since=since) == expected


def test_offset_cutoff_uses_flag_creation_across_midnight(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "coral", "2032-02-01 01:29:59", "context")
    _dated_flag(conn, "violet", "2032-02-01 01:30:00", "misfire")

    since = "2032-01-31T23:30:00-02:00"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"violet": (1, 1)}, since)


def test_date_only_cutoff_includes_midnight_utc(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "amber", "2032-01-31 23:59:59", "misfire")
    _dated_flag(conn, "teal", "2032-02-01 00:00:00", "context")

    since = "2032-02-01"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"teal": (1, 0)}, since)


def test_filtered_audit_uses_highest_id_for_tied_times(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "teal", "2032-02-01 01:30:00", "context", "misfire")
    since = "2032-02-01 01:30:00"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"teal": (1, 1)}, since)


def test_stored_offsets_are_compared_as_instants(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "amber", "2032-02-01T02:29:59+01:00", "misfire")
    _dated_flag(conn, "teal", "2032-01-31T23:30:00-02:00", "context")

    since = "2032-02-01 01:30:00"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"teal": (1, 0)}, since)


def test_invalid_verdict_leaves_flag_open(conn: sqlite3.Connection) -> None:
    flag_id = inv.record_flag(conn, member_id=17, dimension="amber")
    with pytest.raises(ValueError):
        _investigate(conn, flag_id, "maybe")
    assert [row["id"] for row in inv.open_flags(conn)] == [flag_id]
    assert _history(conn) == []
    assert inv.misfire_audit(conn) == _expected_audit({})


def test_missing_flag_leaves_no_investigation(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        _investigate(conn, 9999, "misfire")
    assert inv.open_flags(conn) == []
    assert _history(conn) == []
    assert inv.misfire_audit(conn) == _expected_audit({})


def _pending_investigation(conn: sqlite3.Connection, flag_id: int, verdict: str) -> None:
    # Defer only the commit so a second connection can read during the real write.
    writer = Mock(wraps=conn)
    writer.commit.return_value = None
    _investigate(writer, flag_id, verdict)
    assert conn.in_transaction
    assert _history(conn)[-1] == (flag_id, verdict)


def test_rolled_back_investigation_leaves_flag_open(
    conn: sqlite3.Connection, reader: sqlite3.Connection,
) -> None:
    flag_id = inv.record_flag(conn, member_id=17, dimension="amber")
    _pending_investigation(conn, flag_id, "misfire")
    assert inv.open_flags(conn) == []
    assert [row["id"] for row in inv.open_flags(reader)] == [flag_id]
    assert inv.misfire_audit(reader) == _expected_audit({})
    conn.rollback()
    assert [row["id"] for row in inv.open_flags(conn)] == [flag_id]
    assert _history(reader) == []
    assert inv.misfire_audit(reader) == _expected_audit({})


@pytest.mark.parametrize("seed", range(10))
def test_investigation_history(
    conn: sqlite3.Connection, reader: sqlite3.Connection, seed: int,
) -> None:
    rng = random.Random(seed)
    members = (17, 18, 19)
    dimensions = ("amber", "teal", "coral", "violet")
    verdicts = ("misfire", "context", "performance")
    flags: dict[int, tuple[int, str]] = {}
    history: list[tuple[int, str]] = []
    failures = []

    def check(step: int, action: str) -> None:
        latest = dict(history)
        assert _history(reader) == history, (step, action)
        for member in (None, *members):
            expected_open = [
                (fid, owner, dim, "open") for fid, (owner, dim) in flags.items()
                if fid not in latest and (member is None or owner == member)
            ]
            rows = inv.open_flags(reader, member_id=member)
            assert [
                (r["id"], r["member_id"], r["dimension"], r["status"]) for r in rows
            ] == expected_open, (step, action, member)

        totals = Counter(flags[fid][1] for fid in latest)
        misses = Counter(flags[fid][1] for fid, v in latest.items() if v == "misfire")
        expected = _expected_audit({dim: (n, misses[dim]) for dim, n in totals.items()})
        actual = inv.misfire_audit(reader)
        # Run the entire history even if the first retry already skewed the audit.
        if actual != expected:
            failures.append((step, action, actual, expected))

    draws = [
        "flag", "flag", "investigate", "revise", "repeat", "invalid", "missing",
        "rollback", "overlap",
    ] * 5 + ["flag", "investigate"]
    rng.shuffle(draws)
    actions = ["flag", "misfire", "repeat", *draws]
    assert len(actions) == 50
    for step, action in enumerate(actions, 1):
        latest = dict(history)
        if action == "flag":
            owner = 17 if step == 1 else rng.choice(members)
            dim = "amber" if step == 1 else rng.choice(dimensions)
            fid = inv.record_flag(conn, member_id=owner, dimension=dim)
            assert fid not in flags
            flags[fid] = owner, dim
        elif action == "invalid":
            with pytest.raises(ValueError):
                _investigate(conn, rng.choice(list(flags)), "maybe")
        elif action == "missing":
            with pytest.raises(ValueError):
                _investigate(conn, 9999, "context")
        else:
            if action == "misfire":
                fid, verdict = next(iter(flags)), "misfire"
            elif action == "repeat":
                fid, verdict = history[-1]
            else:
                pending = [fid for fid in flags if fid not in latest]
                candidates = list(latest) if action == "revise" else pending or list(flags)
                fid = rng.choice(candidates)
                verdict = rng.choice([v for v in verdicts if v != latest.get(fid)])
            if action in ("rollback", "overlap"):
                _pending_investigation(conn, fid, verdict)
                check(step, "pending " + action)
                if action == "rollback":
                    conn.rollback()
                else:
                    conn.commit()
            else:
                _investigate(conn, fid, verdict)
            if action != "rollback":
                history.append((fid, verdict))
        check(step, action)

    assert not failures, failures[:1]

"""Fractional clock units and UTC offsets in the misfire audit."""

from __future__ import annotations

import sqlite3

import pytest

from ascend.analysis import investigation as inv
from tests.test_investigation import conn as conn
from tests.test_investigation_model import _dated_flag, _expected_audit


def test_fractional_hour_cutoff(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "coral", "2032-05-10 10:15:00", "context")
    _dated_flag(conn, "amber", "2032-05-10 10:30:00", "misfire")

    since = "2032-05-10T10.5"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"amber": (1, 1)}, since)


def test_fractional_minute_cutoff(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "amber", "2032-05-10 10:30:15", "misfire")
    _dated_flag(conn, "teal", "2032-05-10 10:30:30", "context")

    since = "2032-05-10T10:30.5"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"teal": (1, 0)}, since)


@pytest.mark.parametrize("since", [
    "2032-05-10T10:00:00+02.5",
    "2032-05-10T10:00:00+02:00.5",
])
def test_fractional_offset_without_seconds_uses_text_comparison(
    conn: sqlite3.Connection, since: str,
) -> None:
    _dated_flag(conn, "amber", "2032-05-10 08:00:00", "misfire")
    _dated_flag(conn, "teal", "2032-05-11 00:00:00", "context")
    # Even a later clock time on the same day sorts before the cutoff's T.
    _dated_flag(conn, "coral", "2032-05-10 23:59:59", "performance")

    assert inv.misfire_audit(conn, since=since) == _expected_audit({"teal": (1, 0)}, since)


def test_stored_fractional_hour_at_utc_cutoff(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "coral", "2032-05-10T12,49+02:00", "context")
    _dated_flag(conn, "amber", "2032-05-10T12,5+02:00", "misfire")

    since = "2032-05-10T10:30:00Z"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"amber": (1, 1)}, since)


def test_submicrosecond_fractional_minute_cutoff(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "coral", "2032-05-10 10:30:30", "context")
    _dated_flag(conn, "amber", "2032-05-10 10:30:30.00000006", "misfire")

    # One billionth of a minute is 60 nanoseconds.
    since = "2032-05-10T10:30,500000001Z"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"amber": (1, 1)}, since)


def test_stored_fractional_minute_with_explicit_offset_seconds(
    conn: sqlite3.Connection,
) -> None:
    _dated_flag(conn, "amber", "2032-05-10T10:30,5Z", "misfire")
    _dated_flag(conn, "teal", "2032-05-10T10:30,500000001Z", "context")

    since = "2032-05-10T10:30:30-00:00:00.00000006"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"teal": (1, 0)}, since)


@pytest.mark.parametrize("created_at", [
    "2032-05-10T10:00:00+02.5",
    "2032-05-10T10:00:00+02:00.5",
    "20320510t055959-0200,5",
    "2032-05-10T09.5+01:30.5",
    "2032-05-10T10:00:00+02:00:00.5",
])
def test_stored_offset_fraction_keeps_fractional_seconds(
    conn: sqlite3.Connection, created_at: str,
) -> None:
    _dated_flag(conn, "amber", created_at, "misfire")

    since = "2032-05-10T07:59:59.5Z"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"amber": (1, 1)}, since)
    later = "2032-05-10T07:59:59.500000001Z"
    assert inv.misfire_audit(conn, since=later) == _expected_audit({}, later)


@pytest.mark.parametrize("since, created_at", [
    ("0001-01-01T00.5+00:15", "0001-01-01 00:15:00"),
    ("0001-01-01T00:15:00Z", "0001-01-01T00.5+00:15"),
    ("0001-01-01T00:30:00+00:15", "0001-01-01 00:15:00"),
])
def test_fractional_hour_near_utc_minimum(
    conn: sqlite3.Connection, since: str, created_at: str,
) -> None:
    _dated_flag(conn, "coral", "0001-01-01 00:14:59.999999999", "context")
    _dated_flag(conn, "amber", created_at, "misfire")

    assert inv.misfire_audit(conn, since=since) == _expected_audit({"amber": (1, 1)}, since)
    later = "0001-01-01T00:15:00.000000001Z"
    assert inv.misfire_audit(conn, since=later) == _expected_audit({}, later)


def test_fractional_minute_near_utc_minimum(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "coral", "0001-01-01 00:00:00", "context")
    _dated_flag(conn, "amber", "0001-01-01 00:00:00.00000001", "misfire")

    # The clock adds 30 seconds and 60 ns. The offset removes 30 seconds and 50 ns.
    since = "0001-01-01T00:00,500000001+00:00:30.00000005"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"amber": (1, 1)}, since)


@pytest.mark.parametrize("since", [
    "0001-01-01T00.25+00:30",
    "0001-01-01T00.5+00:30:00.00000001",
])
def test_fractional_hour_still_before_utc_minimum_uses_text(
    conn: sqlite3.Connection, since: str,
) -> None:
    _dated_flag(conn, "coral", "0001-01-01 23:59:59", "context")
    _dated_flag(conn, "amber", "0001-01-02 00:00:00", "misfire")

    assert inv.misfire_audit(conn, since=since) == _expected_audit({"amber": (1, 1)}, since)


def test_fractional_offset_seconds_at_utc_minimum(conn: sqlite3.Connection) -> None:
    _dated_flag(conn, "coral", "0001-01-01 00:00:00+00.50000001", "context")
    _dated_flag(conn, "amber", "0001-01-01 00:00:00+00.5", "misfire")

    since = "0001-01-01T00:00:00+00:00:00.5"
    assert inv.misfire_audit(conn, since=since) == _expected_audit({"amber": (1, 1)}, since)

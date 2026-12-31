"""Biweekly dates stored by the CLI and executed by the generated launch agent."""

import os
import plistlib
import re
import shlex
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.audit import read_audit
from ascend.scheduler import compute_next_run
from tests.test_schedule import _capture_json, _init, isolated_home as isolated_home


@contextmanager
def _at(stamp):
    moment = datetime.fromisoformat(stamp)

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.replace(tzinfo=UTC).astimezone(tz) if tz else moment

    with (
        patch("ascend.scheduler.datetime", FixedTime),
        patch("ascend.commands.schedule.datetime", FixedTime),
        patch("ascend.audit.datetime", FixedTime),
    ):
        yield


def _add(day, stamp, *, launchd=False):
    _init()
    args = ["schedule", "add", "roll-call", "roster list --json", "--biweekly", day]
    if not launchd:
        args.append("--no-launchd")
    with _at(stamp):
        return _capture_json(args)


def _stored():
    row, = _capture_json(["schedule", "list"])
    return row


def _roster_runs():
    # Count the scheduled command itself, independently of schedule-run's bookkeeping.
    return [
        datetime.fromisoformat(entry["timestamp"]).strftime("%Y-%m-%d %H:%M")
        for entry in read_audit(last_n=100) if entry["command"] == "roster list"
    ]


def test_add_skips_first_thursday() -> None:
    added = _add("Thursday", "2026-01-01 08:00")
    assert _stored()["next_run"] == added["next_run"] == "2026-01-08 09:00"


def test_run_on_second_thursday_advances_to_fourth() -> None:
    _add("Thursday", "2026-01-01 08:00")
    with _at("2026-01-08 09:00"):
        ran = _capture_json(["schedule", "run", "roll-call"])

    assert ran["error"] is None
    assert _roster_runs() == ["2026-01-08 09:00"]
    assert _stored()["next_run"] == ran["next_run"] == "2026-01-22 09:00"


def test_enable_after_second_sunday_recomputes_next_run() -> None:
    _add("Sunday", "2026-02-01 08:00")
    with _at("2026-02-01 10:00"):
        _capture_json(["schedule", "disable", "roll-call"])
    assert _stored()["next_run"] is None
    with _at("2026-02-08 10:00"):
        enabled = _capture_json(["schedule", "enable", "roll-call"])

    row = _stored()
    assert row["enabled"] == 1
    assert row["next_run"] == enabled["next_run"] == "2026-02-22 09:00"


def test_after_fourth_thursday_skips_fifth_and_crosses_year() -> None:
    added = _add("Thursday", "2026-12-24 10:00")
    assert _stored()["next_run"] == added["next_run"] == "2027-01-14 09:00"


@pytest.mark.parametrize(
    "created", ["2026-03-22 10:00", "2026-03-24 10:00"], ids=["overdue", "not-yet-due"],
)
def test_manual_run_on_fifth_monday_executes_immediately(created: str) -> None:
    _add("Monday", created)
    with _at("2026-03-30 08:00"):
        ran = _capture_json(["schedule", "run", "roll-call"])

    assert ran["error"] is None
    assert _roster_runs() == ["2026-03-30 08:00"]
    row = _stored()
    assert row["last_run"] == ran["ran_at"] == "2026-03-30 08:00"
    assert row["next_run"] == ran["next_run"] == "2026-04-13 09:00"


def test_unknown_biweekly_day_is_not_stored() -> None:
    result = _add("notaday", "2026-01-01 08:00")
    assert result["error"] == "Unknown day: notaday"
    assert _capture_json(["schedule", "list"]) == []


@pytest.mark.parametrize(("after", "expected"), [
    (datetime(2026, 1, 1, 8), "2026-01-01 09:00"),
    (datetime(2026, 1, 8, 9), "2026-01-09 09:00"),
], ids=["weekday-only", "month-day-only"])
def test_ordinary_cron_matches_either_day(after: datetime, expected: str) -> None:
    assert compute_next_run("0 9 9,23 * 4", after=after) == expected


def test_ordinary_cron_with_multiple_weekdays_and_date_ranges() -> None:
    after = datetime(2026, 1, 1, 9)
    assert compute_next_run("0 9 8-14,22-28 * 1,4", after=after) == "2026-01-05 09:00"


def _january_triggers(plist):
    """Simulate launchd wakeups separately from the commands they actually run."""
    intervals = plist["StartCalendarInterval"]
    if isinstance(intervals, dict):
        intervals = [intervals]
    triggers = set()
    for interval in intervals:
        if interval.get("Month", 1) != 1:
            continue
        for day in range(1, 32):
            when = datetime(2026, 1, day, interval["Hour"], interval["Minute"])
            # launchd.plist(5) uses either Day or Weekday when both are set.
            if "Day" in interval or "Weekday" in interval:
                weekdays = (when.isoweekday(), when.isoweekday() % 7)
                if interval.get("Day") != day and interval.get("Weekday") not in weekdays:
                    continue
            triggers.add(when)
    return sorted(triggers)


RUN_AT = """
import sys
from ascend.cli import main
from tests.test_schedule_biweekly_dates import _at

with _at(sys.argv.pop(1)):
    sys.exit(main())
"""


def _launch(plist, home, when):
    # Run the generated command with a frozen clock, without login startup files.
    root = Path(__file__).resolve().parents[1]
    args = plist["ProgramArguments"]
    cli = [sys.executable, "-B", "-c", RUN_AT, when.isoformat()]
    if args[0] == "test-ascend":
        argv = cli + args[1:]
    else:
        # A shell guard may check the date before invoking schedule-run.
        stamp = int(when.replace(tzinfo=UTC).timestamp())
        date_args = f"-r {stamp}" if sys.platform == "darwin" else f"-d @{stamp}"
        date = f'date() {{ /bin/date -u {date_args} "$@"; }}'
        index = args.index("-c") + 1
        command = args[index].replace("/bin/date", "date")
        # Replace the whole executable token, including any quotes around its path.
        command = re.sub(r"""(['"]?)test-ascend\1""", lambda _: shlex.join(cli), command)
        shell = args[0]
        if shell == "/bin/zsh" and not Path(shell).exists():
            shell = "/bin/bash"
        argv = [shell, "-f", "-c", f"{date}\n{command}", *args[index + 1:]]
    result = subprocess.run(
        argv, cwd=home, capture_output=True, text=True,
        env={
            **plist.get("EnvironmentVariables", {}),
            "HOME": str(home),
            "PATH": "/bin:/usr/bin",
            "PYTHONPATH": os.pathsep.join((str(root / "src"), str(root))),
            "TZ": "UTC",
        },
    )
    assert not result.stderr, (when, result.stderr)


@pytest.mark.parametrize(("weekday", "expected"), [
    ("Thursday", ["2026-01-08 09:00", "2026-01-22 09:00"]),
    ("Wednesday", ["2026-01-14 09:00", "2026-01-28 09:00"]),
])
def test_generated_schedule_executes_only_second_and_fourth_occurrences(
    isolated_home, monkeypatch, weekday: str, expected: list[str],
) -> None:
    home = isolated_home.parent
    monkeypatch.setattr("ascend.scheduler.Path.home", lambda: home)
    monkeypatch.setattr("ascend.scheduler._find_ascend_path", lambda: "test-ascend")
    with patch("ascend.scheduler.subprocess.run"):
        added = _add(weekday, "2026-01-01 08:00", launchd=True)
    assert "plist" in added, added
    plist = plistlib.loads(Path(added["plist"]).read_bytes())

    next_run = None
    for when in _january_triggers(plist):
        _launch(plist, home, when)
        if when == datetime.fromisoformat(expected[0]):
            next_run = _stored()["next_run"]

    assert _roster_runs() == expected
    assert next_run == expected[1]

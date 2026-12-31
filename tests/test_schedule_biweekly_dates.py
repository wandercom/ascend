"""Biweekly dates stored by the CLI and executed by the generated launch agent."""

import os
import plistlib
import re
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from ascend.audit import read_audit
from ascend.commands import schedule
from ascend.scheduler import _expand_field, compute_next_run, parse_cron, write_plist
from tests.test_schedule import _capture, _capture_json, _init, isolated_home as isolated_home


@pytest.fixture
def _inherited_marker(request, monkeypatch):
    # Simulate the parent process before _agent_home isolates the test.
    name = getattr(request, "param", None)
    if name is not None:
        monkeypatch.setenv("ASCEND_BIWEEKLY_SCHEDULE", name)


@pytest.fixture(autouse=True)
def _agent_home(isolated_home, monkeypatch, _inherited_marker):
    monkeypatch.delenv("ASCEND_BIWEEKLY_SCHEDULE", raising=False)
    monkeypatch.setattr("ascend.scheduler.Path.home", lambda: isolated_home.parent)
    monkeypatch.setattr("ascend.scheduler._find_ascend_path", lambda: "test-ascend")


@contextmanager
def _at(stamp):
    moment = datetime.fromisoformat(stamp)

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if moment.tzinfo is not None:
                # An aware launch time is in the machine's zone. The simulated
                # login shell can override the process's local zone via TZ.
                if tz:
                    return moment.astimezone(tz)
                local = ZoneInfo(os.environ["TZ"]) if "TZ" in os.environ else moment.tzinfo
                return moment.astimezone(local).replace(tzinfo=None)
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


def _insert_schedule(home, name, expr, *, enabled=True):
    _init()
    with closing(sqlite3.connect(home / "ascend.db")) as conn, conn:
        conn.execute(
            """INSERT INTO schedules (name, command, cron_expr, enabled)
               VALUES (?, 'roster list --json', ?, ?)""",
            (name, expr, enabled),
        )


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


def _launch(plist, home, when, *, login_tz="UTC"):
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
            **({"TZ": login_tz} if login_tz is not None else {}),
        },
    )
    assert not result.stderr, (when, result.stderr)
    assert result.returncode == 0, (when, result.returncode)


@pytest.mark.parametrize("_inherited_marker", ["roll-call", "other-job"], indirect=True)
def test_manual_run_with_inherited_launch_marker(monkeypatch) -> None:
    with patch("ascend.scheduler.subprocess.run"):
        added = _add("Monday", "2026-03-22 10:00", launchd=True)
    with _at("2026-03-30 08:00"):
        ran = _capture_json(["schedule", "run", "roll-call"])
    assert ran["error"] is None
    assert _roster_runs() == ["2026-03-30 08:00"]
    assert _stored()["next_run"] == ran["next_run"] == "2026-04-13 09:00"

    # A marker installed explicitly after setup must still guard automatic runs.
    plist = plistlib.loads(Path(added["plist"]).read_bytes())
    for key, value in plist["EnvironmentVariables"].items():
        monkeypatch.setenv(key, value)
    with _at("2026-03-30 09:00"):
        _capture(["schedule-run", "roll-call"])
    assert _roster_runs() == ["2026-03-30 08:00"]
    with _at("2026-04-13 09:00"):
        _capture(["schedule-run", "roll-call"])
    assert _roster_runs() == ["2026-03-30 08:00", "2026-04-13 09:00"]


@pytest.mark.parametrize(("weekday", "expected"), [
    ("Thursday", ["2026-01-08 09:00", "2026-01-22 09:00"]),
    ("Wednesday", ["2026-01-14 09:00", "2026-01-28 09:00"]),
    ("FRI", ["2026-01-09 09:00", "2026-01-23 09:00"]),
    ("sat", ["2026-01-10 09:00", "2026-01-24 09:00"]),
    ("sUn", ["2026-01-11 09:00", "2026-01-25 09:00"]),
    ("Monday", ["2026-01-12 09:00", "2026-01-26 09:00"]),
    ("tuesday", ["2026-01-13 09:00", "2026-01-27 09:00"]),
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


@pytest.mark.parametrize(("expr", "days"), [
    ("0 9 * * 4", {1, 8, 15, 22, 29}),
    ("0 9 8-14,22-28 * 4", {1, 15, 29, *range(8, 15), *range(22, 29)}),
    ("0 9 9,23 * 4", {1, 8, 9, 15, 22, 23, 29}),
    ("0 9 1 * 0", {1, 4, 11, 18, 25}),
    ("0 9 1 * 7", {1}),
    ("0 9 1,1 1,4 7,4,4", {1, 8, 15, 22, 29}),
])
def test_ordinary_plist_matches_either_day(isolated_home, expr, days) -> None:
    path = write_plist("plain", expr, isolated_home / "schedules")
    plist = plistlib.loads(path.read_bytes())
    assert {when.day for when in _january_triggers(plist)} == days
    assert "ASCEND_BIWEEKLY_SCHEDULE" not in plist.get("EnvironmentVariables", {})
    assert compute_next_run(expr, datetime(2026, 1, 1, 8)) == "2026-01-01 09:00"


@pytest.mark.parametrize("expr", ["0 9 * * 1-5", "0 9 0,32-1000,99999999999999999999 * 1-5"])
def test_unmatchable_dates_preserve_valid_weekday_intervals(isolated_home, expr) -> None:
    path = write_plist("plain", expr, isolated_home / "schedules")
    plist = plistlib.loads(path.read_bytes())
    assert plist["StartCalendarInterval"] == [
        {"Weekday": day, "Hour": 9, "Minute": 0} for day in range(1, 6)
    ]
    assert compute_next_run(expr, datetime(2026, 1, 2, 10)) == "2026-01-05 09:00"


@pytest.mark.parametrize("expr", [
    "0 09 8-14,22-28 * 4",
    "0  9 8-14,22-28 * 4",
    "0 9 8-14,22-28 * 4,4",
    "0 9 8-14,22-28 * 04",
])
def test_stored_cron_outside_the_exact_legacy_cli_encoding(isolated_home, expr) -> None:
    _insert_schedule(isolated_home, "plain", expr)
    with _at("2026-01-01 08:00"):
        enabled = _capture_json(["schedule", "enable", "plain"])
    assert enabled["next_run"] == "2026-01-01 09:00"
    with _at("2026-01-08 09:00"):
        ran = _capture_json(["schedule", "run", "plain"])
    assert ran["next_run"] == "2026-01-09 09:00"
    assert _stored()["cron_expr"] == expr


@pytest.mark.parametrize(("expr", "expected"), [
    ("0 10 8-14,22-28 * 4", "2026-01-01 10:00"),
    ("30 14 8-14,22-28 * 4", "2026-01-01 14:30"),
    ("0 0 8-14,22-28 * 0", "2026-01-04 00:00"),
    ("15 0 * * 0#2,0#4", "2026-01-11 00:15"),
])
def test_custom_clock_requires_an_explicit_biweekly_rule(isolated_home, expr, expected) -> None:
    _insert_schedule(isolated_home, "custom", expr)
    with _at("2026-01-01 00:00"):
        enabled = _capture_json(["schedule", "enable", "custom"])
        ran = _capture_json(["schedule", "run", "custom"])
    assert enabled["next_run"] == ran["next_run"] == _stored()["next_run"] == expected


def _thursday_agent():
    with patch("ascend.scheduler.subprocess.run"):
        added = _add("Thu", "2026-01-01 08:00", launchd=True)
    return plistlib.loads(Path(added["plist"]).read_bytes())


@pytest.mark.parametrize(("wakeups", "ran_at"), [
    ([9], 9),
    ([8, 9], 9),
    ([9, 9, 10], 9),
    ([10], 10),
])
def test_deferred_wakeup_runs_once_when_due(isolated_home, wakeups, ran_at) -> None:
    plist = _thursday_agent()
    for hour in wakeups:
        _launch(plist, isolated_home.parent, datetime(2026, 1, 8, hour))
    assert _roster_runs() == [f"2026-01-08 {ran_at:02d}:00"]
    assert _stored()["next_run"] == "2026-01-22 09:00"


def test_overlapping_launch_cannot_reclaim_the_same_occurrence(monkeypatch) -> None:
    plist = _thursday_agent()
    for key, value in plist["EnvironmentVariables"].items():
        monkeypatch.setenv(key, value)
    calls = []

    def command(argv):
        calls.append(argv)
        if len(calls) == 1:
            # A second connection arrives before the first command returns.
            _capture(["schedule", "run", "roll-call"])

    with _at("2026-01-08 09:00"), patch("ascend.cli.main", command):
        _capture(["schedule", "run", "roll-call"])
    assert calls == [["roster", "list", "--json"]]
    assert _stored()["next_run"] == "2026-01-22 09:00"


def test_overdue_launch_checks_the_time_again_and_honors_disable(monkeypatch) -> None:
    plist = _thursday_agent()
    for key, value in plist["EnvironmentVariables"].items():
        monkeypatch.setenv(key, value)
    # The January 8 wakeup was missed altogether.
    with _at("2026-01-22 08:59"):
        _capture(["schedule", "run", "roll-call"])
    assert _roster_runs() == []
    assert _stored()["next_run"] == "2026-01-08 09:00"
    with _at("2026-01-22 09:00"):
        _capture(["schedule", "run", "roll-call"])
        _capture_json(["schedule", "disable", "roll-call"])
    with _at("2026-02-12 09:00"):
        _capture(["schedule", "run", "roll-call"])
    assert _roster_runs() == ["2026-01-22 09:00"]
    assert _stored()["next_run"] is None


@pytest.mark.parametrize(("zone", "audit_times"), [
    ("UTC", ["2026-01-08 09:00", "2026-01-22 09:00"]),
    ("Australia/Sydney", ["2026-01-07 22:00", "2026-01-21 22:00"]),
])
def test_launchd_uses_machine_calendar_despite_login_tz_utc(
    isolated_home, zone, audit_times,
) -> None:
    plist = _thursday_agent()
    for day in (8, 22):
        when = datetime(2026, 1, day, 9, tzinfo=ZoneInfo(zone))
        _launch(plist, isolated_home.parent, when)
    assert _roster_runs() == audit_times
    row = _stored()
    assert row["last_run"] == "2026-01-22 09:00"
    assert row["next_run"] == "2026-02-12 09:00"


@pytest.mark.parametrize("name", ["", "--crew's $call & <check>", "Équipe du matin"])
def test_automatic_run_uses_literal_name_with_no_login_tz(isolated_home, name) -> None:
    _init()
    with _at("2026-01-01 08:00"), patch("ascend.scheduler.subprocess.run"):
        _capture(["schedule", "add", "--biweekly", "tHu", "--", name, "ascend roster list"])
    directory = isolated_home.parent / "Library" / "LaunchAgents"
    plist = plistlib.loads((directory / f"com.ascend.schedule.{name}.plist").read_bytes())
    assert plist["EnvironmentVariables"]["ASCEND_BIWEEKLY_SCHEDULE"] == name
    _launch(plist, isolated_home.parent, datetime(2026, 1, 8, 9), login_tz=None)
    assert _roster_runs() == ["2026-01-08 09:00"]


def test_no_launchd_name_can_exceed_the_filesystem_limit(isolated_home) -> None:
    _init()
    (isolated_home.parent / "Library" / "LaunchAgents").mkdir(parents=True)
    name = "x" * 300
    with _at("2026-01-01 08:00"), patch("ascend.scheduler.subprocess.run") as launchctl:
        _capture_json(["schedule", "add", name, "roster list", "--biweekly", "thu", "--no-launchd"])
        _capture_json(["schedule", "disable", name])
        enabled = _capture_json(["schedule", "enable", name])
    assert enabled["next_run"] == "2026-01-08 09:00"
    assert _stored()["enabled"] == 1
    launchctl.assert_not_called()


def _legacy_schedule(home, *, installed):
    _insert_schedule(home, "roll-call", "0 9 8-14,22-28 * 4", enabled=False)
    label = "com.ascend.schedule.roll-call"
    path = home.parent / "Library" / "LaunchAgents" / f"{label}.plist"
    if installed:
        path.parent.mkdir(parents=True)
        path.write_bytes(plistlib.dumps({
            "Label": label,
            "ProgramArguments": ["/bin/zsh", "-l", "-c", "test-ascend schedule-run roll-call"],
            "StartCalendarInterval": [
                {"Day": day, "Hour": 9, "Minute": 0}
                for day in [*range(8, 15), *range(22, 29)]
            ],
        }))
    return path


def test_existing_ordinary_agent_keeps_both_calendar_fields(isolated_home) -> None:
    _legacy_schedule(isolated_home, installed=False)
    expr = "0 9 8-14,22-28 * 4"
    path = write_plist("roll-call", expr, isolated_home / "schedules")
    original = path.read_bytes()
    with patch("ascend.scheduler.subprocess.run") as launchctl:
        launchctl.return_value.returncode = 0
        with _at("2026-01-01 08:00"):
            enabled = _capture_json(["schedule", "enable", "roll-call"])
        with _at("2026-01-08 09:00"):
            ran = _capture_json(["schedule", "run", "roll-call"])
    assert enabled["next_run"] == "2026-01-01 09:00"
    assert ran["next_run"] == "2026-01-09 09:00"
    assert _stored()["cron_expr"] == expr
    assert path.read_bytes() == original
    launchctl.assert_not_called()


@pytest.mark.parametrize("stale", ["unmarked", "old-shell", "wrong-weekday"])
def test_enable_repairs_old_agent_even_if_row_was_already_upgraded(isolated_home, stale) -> None:
    path = _legacy_schedule(isolated_home, installed=True)
    original = path.read_bytes()
    with _at("2026-01-01 08:00"), patch("ascend.scheduler.subprocess.run") as launchctl:
        launchctl.return_value.returncode = 0
        _capture_json(["schedule", "enable", "roll-call"])
        if stale == "unmarked":
            path.write_bytes(original)
        else:
            agent = plistlib.loads(path.read_bytes())
            if stale == "old-shell":
                agent["ProgramArguments"][-1] = "test-ascend schedule-run roll-call"
            else:
                agent["StartCalendarInterval"]["Weekday"] = 0
            path.write_bytes(plistlib.dumps(agent))
        _capture_json(["schedule", "enable", "roll-call"])
        _capture_json(["schedule", "enable", "roll-call"])
    assert launchctl.call_count == 4
    agent = plistlib.loads(path.read_bytes())
    assert agent["EnvironmentVariables"]["ASCEND_BIWEEKLY_SCHEDULE"] == "roll-call"
    assert datetime(2026, 1, 8, 9) in _january_triggers(agent)
    when = datetime(2026, 1, 8, 9, tzinfo=ZoneInfo("Australia/Sydney"))
    _launch(agent, isolated_home.parent, when)
    assert _roster_runs() == ["2026-01-07 22:00"]


@pytest.mark.parametrize("installed", [False, True])
def test_enable_upgrades_only_existing_biweekly_agent(isolated_home, installed) -> None:
    path = _legacy_schedule(isolated_home, installed=installed)
    with (
        _at("2026-01-01 08:00"),
        patch("ascend.scheduler.subprocess.run") as launchctl,
    ):
        launchctl.return_value.returncode = 0
        enabled = _capture_json(["schedule", "enable", "roll-call"])
    assert enabled["next_run"] == "2026-01-08 09:00"
    if not installed:
        assert not path.exists()
        launchctl.assert_not_called()
        return
    assert [call.args[0] for call in launchctl.call_args_list] == [
        ["launchctl", "unload", str(path)], ["launchctl", "load", str(path)],
    ]
    plist = plistlib.loads(path.read_bytes())
    _launch(plist, isolated_home.parent, datetime(2026, 1, 9, 9))
    _launch(plist, isolated_home.parent, datetime(2026, 1, 22, 9))
    assert _roster_runs() == ["2026-01-22 09:00"]


@pytest.mark.parametrize(("code", "stderr"), [(1, b""), (0, b"Load failed: 5")])
def test_failed_agent_reload_is_reported_and_can_be_retried(isolated_home, code, stderr) -> None:
    path = _legacy_schedule(isolated_home, installed=True)
    original = path.read_bytes()
    with _at("2026-01-01 08:00"), patch("ascend.scheduler.subprocess.run") as launchctl:
        success = subprocess.CompletedProcess([], 0, stderr=b"")
        failure = subprocess.CompletedProcess([], code, stderr=stderr)
        launchctl.side_effect = [success, failure, success, success]
        failed = _capture_json(["schedule", "enable", "roll-call"])
        assert "error" in failed
        assert not _stored()["enabled"]
        assert path.read_bytes() == original
        enabled = _capture_json(["schedule", "enable", "roll-call"])
    assert enabled["enabled"] is True
    assert launchctl.call_count == 4
    agent = plistlib.loads(path.read_bytes())
    assert agent["EnvironmentVariables"]["ASCEND_BIWEEKLY_SCHEDULE"] == "roll-call"


def test_upgrade_never_follows_a_plist_link(isolated_home) -> None:
    path = _legacy_schedule(isolated_home, installed=True)
    other = path.rename(isolated_home / "other.plist")
    original = other.read_bytes()
    path.symlink_to(other)
    with patch("ascend.scheduler.subprocess.run") as launchctl:
        result = _capture_json(["schedule", "enable", "roll-call"])
    assert path.is_symlink()
    assert other.read_bytes() == original
    launchctl.assert_not_called()
    assert "error" in result
    assert not _stored()["enabled"]


@pytest.mark.parametrize("broken", ["truncated", "other-label", "write-failed"])
def test_failed_upgrade_keeps_original_agent_and_rule(isolated_home, broken) -> None:
    path = _legacy_schedule(isolated_home, installed=True)
    if broken == "truncated":
        path.write_bytes(b'<?xml version="1.0"?><plist><dict>')
    elif broken == "other-label":
        path.write_bytes(plistlib.dumps({"Label": "other"}))
    original = path.read_bytes()
    with (
        patch("ascend.scheduler.os.replace", side_effect=OSError("write failed")) as replace,
        patch("ascend.scheduler.subprocess.run") as launchctl,
    ):
        result = _capture_json(["schedule", "enable", "roll-call"])
    assert "error" in result
    assert replace.call_count == int(broken == "write-failed")
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]
    launchctl.assert_not_called()
    row = _stored()
    assert not row["enabled"]
    assert row["cron_expr"] == "0 9 8-14,22-28 * 4"


def test_manual_run_cannot_upgrade_a_replacement_with_the_same_name(isolated_home) -> None:
    path = _legacy_schedule(isolated_home, installed=True)

    def replace_schedule(argv):
        _capture_json(["schedule", "remove", "roll-call"])
        _capture_json(["schedule", "add", "roll-call", "roster list", "--daily"])

    with (
        patch("ascend.cli.main", replace_schedule),
        patch("ascend.commands.schedule.remove_plist"),
        patch("ascend.scheduler.subprocess.run") as launchctl,
    ):
        ran = _capture_json(["schedule", "run", "roll-call"])
    assert ran["error"] is None
    assert _stored()["cron_expr"] == "0 9 * * *"
    assert _stored()["last_run"] is None
    assert plistlib.loads(path.read_bytes())["StartCalendarInterval"] == {"Hour": 9, "Minute": 0}
    launchctl.assert_not_called()


@pytest.mark.parametrize("biweekly", [False, True])
def test_stored_rule_can_still_be_listed_by_previous_binary(biweekly) -> None:
    if biweekly:
        _add("Thursday", "2026-01-01 08:00")
    else:
        _init()
        _capture_json(["schedule", "add", "plain", "roster list", "--weekly", "Thu", "--no-launchd"])
    expr = _stored()["cron_expr"]
    fields = parse_cron(expr)
    # The previous describe_cron expands the weekday field for weekday-only
    # rules. It displays mixed day-of-month/weekday rules verbatim.
    if fields["dom"] == fields["month"] == "*":
        assert _expand_field(fields["dow"], 0, 6) == {4}
    else:
        assert fields["dom"] == "8-14,22-28"
    expected = "2026-01-08 09:00" if biweekly else "2026-01-01 09:00"
    assert compute_next_run(expr, datetime(2026, 1, 1, 8)) == expected


def test_downgrade_restores_numeric_cron_for_previous_runner(isolated_home) -> None:
    _add("THU", "2026-01-01 08:00")
    with closing(sqlite3.connect(isolated_home / "ascend.db")) as conn, conn:
        conn.executemany(
            "INSERT INTO schedules (name, command, cron_expr) VALUES (?, 'roster list', ?)",
            [("old-marker", "15 0 * * 0#2,0#4"), ("ordinary", "0 9 9,23 * 4")],
        )
    schedule.downgrade_biweekly_rules()
    schedule.downgrade_biweekly_rules()
    rows = _capture_json(["schedule", "list"])
    assert {row["name"]: row["cron_expr"] for row in rows} == {
        "roll-call": "0 9 8-14,22-28 * 4",
        "old-marker": "15 0 8-14,22-28 * 0",
        "ordinary": "0 9 9,23 * 4",
    }

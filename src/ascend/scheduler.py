"""Scheduler — cron parsing, next-run computation, launchd plist generation."""

from __future__ import annotations

import errno
import os
import plistlib
import shlex
import shutil
import stat
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Optional, TypedDict
from xml.parsers.expat import ExpatError
from xml.sax.saxutils import escape

# Day name → cron weekday (0=Sunday in cron, but Python weekday 0=Monday)
_DAY_MAP = {
    "sunday": 0, "sun": 0,
    "monday": 1, "mon": 1,
    "tuesday": 2, "tue": 2,
    "wednesday": 3, "wed": 3,
    "thursday": 4, "thu": 4,
    "friday": 5, "fri": 5,
    "saturday": 6, "sat": 6,
}

_CRON_WEEKDAY_TO_PYTHON = {0: 6, 1: 0, 2: 1, 3: 2, 4: 3, 5: 4, 6: 5}

_BIWEEKLY_DAYS = "8-14,22-28"
_BIWEEKLY_WEEKDAYS = {f"{day}#2,{day}#4": day for day in _CRON_WEEKDAY_TO_PYTHON}
_LAUNCHD_SCHEDULE = "ASCEND_BIWEEKLY_SCHEDULE"

_PLIST_TEMPLATE = """\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" \
"http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/zsh</string>
        <string>-l</string>
        <string>-c</string>
        <string>{command}</string>
    </array>{environment}
    <key>StartCalendarInterval</key>
{calendar_intervals}
    <key>StandardOutPath</key>
    <string>{log_path}</string>
    <key>StandardErrorPath</key>
    <string>{log_path}</string>
</dict>
</plist>
"""


class CronFields(TypedDict):
    minute: str
    hour: str
    dom: str
    month: str
    dow: str


def schedule_to_cron(
    daily: bool = False,
    weekdays: bool = False,
    weekly: Optional[str] = None,
    biweekly: Optional[str] = None,
    monthly: Optional[str] = None,
    quarterly: bool = False,
    hour: int = 9,
    minute: int = 0,
) -> str:
    """Convert human-friendly schedule spec to a cron expression.

    Returns a standard 5-field cron: minute hour day-of-month month day-of-week.
    Use schedule_rule before storing it to preserve biweekly occurrences.
    """
    if daily:
        return f"{minute} {hour} * * *"
    if weekdays:
        return f"{minute} {hour} * * 1-5"
    if weekly:
        day = _DAY_MAP.get(weekly.lower())
        if day is None:
            raise ValueError(f"Unknown day: {weekly}")
        return f"{minute} {hour} * * {day}"
    if biweekly:
        day = _DAY_MAP.get(biweekly.lower())
        if day is None:
            raise ValueError(f"Unknown day: {biweekly}")
        # Biweekly: 2nd and 4th occurrence → days 8-14 and 22-28
        return f"{minute} {hour} {_BIWEEKLY_DAYS} * {day}"
    if monthly:
        # monthly is a comma-separated string of day numbers
        return f"{minute} {hour} {monthly} * *"
    if quarterly:
        # First day of each quarter
        return f"{minute} {hour} 1 1,4,7,10 *"
    raise ValueError("No schedule frequency specified")


def parse_cron(expr: str) -> dict:
    """Parse a 5-field cron expression into components.

    Returns dict with keys: minute, hour, dom, month, dow
    Each value is a string (may contain *, ranges, lists).
    """
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Expected 5 cron fields, got {len(parts)}: {expr}")
    return {
        "minute": parts[0],
        "hour": parts[1],
        "dom": parts[2],
        "month": parts[3],
        "dow": parts[4],
    }


def _expand_field(
    field: str, min_val: int, max_val: int, *, bounded: bool = False,
) -> set[int]:
    """Expand a cron field, optionally limiting it to possible calendar values."""
    if field == "*":
        return set(range(min_val, max_val + 1))
    values: set[int] = set()
    for part in field.split(","):
        if "-" in part:
            start, end = map(int, part.split("-", 1))
        else:
            start = end = int(part)
        if bounded:
            # Discard impossible dates before materializing a large range.
            start = max(start, min_val)
            end = min(end, max_val)
        values.update(range(start, end + 1))
    return values


def _biweekly_weekday(fields: dict[str, str]) -> Optional[int]:
    if fields["month"] == "*" and fields["dom"] in ("*", _BIWEEKLY_DAYS):
        return _BIWEEKLY_WEEKDAYS.get(fields["dow"])
    return None


def is_biweekly_rule(cron_expr: str) -> bool:
    return _biweekly_weekday(parse_cron(cron_expr)) is not None


def schedule_rule(cron_expr: str, *, downgrade: bool = False) -> str:
    """Translate the CLI's biweekly rule at the storage boundary only.

    Older schedule-add only emitted this combination of days and a single
    weekday for --biweekly. Generic cron callers must still match either day.
    Keep the day ranges so even the old schedule list displays the expression
    verbatim instead of trying to parse the occurrence tokens as integers.
    """
    fields = parse_cron(cron_expr)
    day = _biweekly_weekday(fields)
    if day is None:
        if downgrade or fields["dow"] not in ("0", "1", "2", "3", "4", "5", "6"):
            return cron_expr
        minute, hour = fields["minute"], fields["hour"]
        if not minute.isdecimal() or not hour.isdecimal():
            return cron_expr
        day = int(fields["dow"])
        # Only the exact spelling emitted by schedule_to_cron is a legacy
        # candidate. Preserve padded fields and custom whitespace as cron.
        if cron_expr != f"{int(minute)} {int(hour)} {_BIWEEKLY_DAYS} * {day}":
            return cron_expr
    dow = str(day) if downgrade else f"{day}#2,{day}#4"
    return f"{fields['minute']} {fields['hour']} {_BIWEEKLY_DAYS} * {dow}"


def _biweekly_date(when: datetime, weekday: int) -> bool:
    occurrence = (when.day - 1) // 7 + 1
    return when.weekday() == _CRON_WEEKDAY_TO_PYTHON[weekday] and occurrence in (2, 4)


def is_biweekly_launch(name: str) -> bool:
    """Manual invocations, including runs of another job, have no matching marker."""
    return os.environ.get(_LAUNCHD_SCHEDULE) == name


def _launch_time(fields: dict[str, str]) -> tuple[int, int]:
    """Use the same hour and minute for launchd and its wake-from-sleep check."""
    hours = _expand_field(fields["hour"], 0, 23)
    minutes = _expand_field(fields["minute"], 0, 59)
    hour = min(hours) if len(hours) <= 2 else 9
    minute = min(minutes) if len(minutes) <= 2 else 0
    return hour, minute


def biweekly_due(cron_expr: str, when: datetime) -> bool:
    fields = parse_cron(cron_expr)
    weekday = _biweekly_weekday(fields)
    return (
        weekday is not None
        and _biweekly_date(when, weekday)
        and (when.hour, when.minute) >= _launch_time(fields)
    )


def compute_next_run(cron_expr: str, after: Optional[datetime] = None) -> str:
    """Compute next run time from a cron expression.

    Returns ISO format datetime string.
    """
    if after is None:
        after = datetime.now()

    fields = parse_cron(cron_expr)
    biweekly = _biweekly_weekday(fields)
    minutes = _expand_field(fields["minute"], 0, 59)
    hours = _expand_field(fields["hour"], 0, 23)
    doms = _expand_field(fields["dom"], 1, 31, bounded=True)
    months = _expand_field(fields["month"], 1, 12, bounded=True)
    dows = {biweekly} if biweekly is not None else _expand_field(fields["dow"], 0, 6, bounded=True)

    dom_any = fields["dom"] == "*"
    dow_any = fields["dow"] == "*"

    # Start searching from the next minute
    candidate = after.replace(second=0, microsecond=0) + timedelta(minutes=1)

    # Search up to 366 days ahead
    max_search = after + timedelta(days=366)

    while candidate < max_search:
        if candidate.month not in months:
            # Jump to first day of next valid month
            candidate = candidate.replace(day=1, hour=0, minute=0) + timedelta(days=32)
            candidate = candidate.replace(day=1, hour=0, minute=0)
            continue

        # Cron semantics: if both dom and dow are restricted (not *),
        # match on EITHER. If only one is restricted, match on that one.
        if biweekly is not None:
            day_match = _biweekly_date(candidate, biweekly)
        elif dom_any and dow_any:
            day_match = True
        elif dom_any:
            # Convert Python weekday (Mon=0) to cron weekday (Sun=0)
            cron_dow = (candidate.weekday() + 1) % 7
            day_match = cron_dow in dows
        elif dow_any:
            day_match = candidate.day in doms
        else:
            # Both restricted: OR semantics
            cron_dow = (candidate.weekday() + 1) % 7
            day_match = candidate.day in doms or cron_dow in dows

        if not day_match:
            candidate = candidate.replace(hour=0, minute=0) + timedelta(days=1)
            continue

        if candidate.hour not in hours:
            candidate = candidate.replace(minute=0) + timedelta(hours=1)
            continue

        if candidate.minute not in minutes:
            candidate += timedelta(minutes=1)
            continue

        return candidate.strftime("%Y-%m-%d %H:%M")

    return ""


def describe_cron(cron_expr: str) -> str:
    """Return a human-readable description of a cron expression."""
    fields = parse_cron(cron_expr)

    time_str = f"{int(fields['hour']):02d}:{int(fields['minute']):02d}" if fields["hour"] != "*" else ""

    if fields["dom"] == "*" and fields["month"] == "*" and fields["dow"] == "*":
        return f"daily at {time_str}" if time_str else "every minute"

    if fields["dom"] == "*" and fields["month"] == "*" and fields["dow"] == "1-5":
        return f"weekdays at {time_str}" if time_str else "weekdays"

    biweekly = _biweekly_weekday(fields)
    if biweekly is not None or (
        fields["dom"] == "*" and fields["month"] == "*" and fields["dow"] != "*"
    ):
        day_names = {0: "Sun", 1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat"}
        if biweekly is not None:
            desc = f"2nd and 4th {day_names[biweekly]} of each month"
            return f"{desc} at {time_str}" if time_str else desc
        dows = _expand_field(fields["dow"], 0, 6)
        days = ", ".join(day_names.get(d, str(d)) for d in sorted(dows))
        return f"every {days} at {time_str}" if time_str else f"every {days}"

    if fields["dow"] == "*" and fields["month"] == "*":
        return f"monthly on day(s) {fields['dom']} at {time_str}" if time_str else f"monthly on {fields['dom']}"

    if fields["month"] != "*" and fields["dom"] != "*":
        return f"on day {fields['dom']} of months {fields['month']} at {time_str}"

    return cron_expr


def _find_ascend_path() -> str:
    """Find the ascend executable path."""
    path = shutil.which("ascend")
    if path:
        return path
    # Fallback: try common locations
    for candidate in ["/usr/local/bin/ascend", str(Path.home() / ".local/bin/ascend")]:
        try:
            if Path(candidate).exists():
                return candidate
        except PermissionError:
            continue
    return "ascend"


def _cron_to_calendar_intervals(cron_expr: str) -> str:
    """Convert cron expression to launchd CalendarInterval XML."""
    fields = parse_cron(cron_expr)
    hour, minute = _launch_time(fields)
    weekday = _biweekly_weekday(fields)

    # Ordinary cron matches either restricted day. Only an explicit biweekly
    # rule wakes weekly and checks the occurrence in schedule-run.
    dates: list[dict[str, int]] = []
    if weekday is not None:
        dates.append({"Weekday": weekday})
    elif fields["dom"] == "*" and fields["dow"] == "*":
        dates.append({})
    else:
        if fields["dom"] != "*":
            days = _expand_field(fields["dom"], 1, 31, bounded=True)
            dates.extend({"Day": day} for day in days)
        if fields["dow"] != "*":
            # Keep launchd's standalone Sunday alias. In a mixed rule, only
            # weekdays 0 through 6 participate in Ascend's OR comparison.
            last = 7 if fields["dom"] == "*" else 6
            weekdays = _expand_field(fields["dow"], 0, last, bounded=True)
            dates.extend({"Weekday": dow} for dow in weekdays)

    if fields["month"] != "*":
        dates = [
            {"Month": month, **date}
            for month in _expand_field(fields["month"], 1, 12, bounded=True)
            for date in dates
        ]
    intervals = [{**date, "Hour": hour, "Minute": minute} for date in dates]

    # Build XML
    if len(intervals) == 1:
        xml = "    <dict>\n"
        for k, v in intervals[0].items():
            xml += f"        <key>{k}</key>\n        <integer>{v}</integer>\n"
        xml += "    </dict>"
    else:
        xml = "    <array>\n"
        for interval in intervals:
            xml += "        <dict>\n"
            for k, v in interval.items():
                xml += f"            <key>{k}</key>\n            <integer>{v}</integer>\n"
            xml += "        </dict>\n"
        xml += "    </array>"
    return xml


def generate_plist(schedule_name: str, schedules_dir: Path) -> str:
    """Generate a launchd plist file for a schedule.

    Returns the plist content as a string.
    """
    label = f"com.ascend.schedule.{schedule_name}"
    ascend_path = _find_ascend_path()
    log_path = str(schedules_dir / f"{schedule_name}.log")

    # We need the cron expression to generate calendar intervals,
    # but this function generates a template. The caller fills in the intervals.
    return label, ascend_path, log_path


def _replace_agent(path: Path, content: bytes) -> None:
    """Publish only complete agents, including when restoring a failed upgrade."""
    if path.is_symlink():
        raise ValueError(f"Unexpected launch agent link at {path}")
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as tmp:
        tmp.write(content)
        tmp.close()
        os.replace(tmp.name, path)


def _plist_content(
    schedule_name: str, cron_expr: str, schedules_dir: Path, *, biweekly: bool,
) -> str:
    label = f"com.ascend.schedule.{schedule_name}"
    ascend_path = _find_ascend_path()
    log_path = str(schedules_dir / f"{schedule_name}.log")
    calendar_xml = _cron_to_calendar_intervals(cron_expr)

    environment = ""
    if biweekly:
        environment = f"""
    <key>EnvironmentVariables</key>
    <dict>
        <key>{_LAUNCHD_SCHEDULE}</key>
        <string>{escape(schedule_name)}</string>
    </dict>"""

    # Pass the same literal name through both the shell and the plist.
    name_arg = shlex.quote(schedule_name)
    if schedule_name.startswith("-"):
        name_arg = f"-- {name_arg}"
    command = f"{shlex.quote(ascend_path)} schedule-run {name_arg}"
    if biweekly:
        # A login startup file can set TZ. Use the machine calendar launchd
        # used to schedule the wakeup, including after a time zone change.
        command = f"unset TZ && {command}"
    return _PLIST_TEMPLATE.format(
        label=escape(label),
        command=escape(command),
        environment=environment,
        calendar_intervals=calendar_xml,
        log_path=escape(log_path),
    )


def write_plist(
    schedule_name: str,
    cron_expr: str,
    schedules_dir: Path,
) -> Optional[Path]:
    """Write a launchd plist file and return its path."""
    biweekly = is_biweekly_rule(cron_expr)
    content = _plist_content(schedule_name, cron_expr, schedules_dir, biweekly=biweekly)
    plist_dir = Path.home() / "Library" / "LaunchAgents"
    plist_dir.mkdir(parents=True, exist_ok=True)
    plist_path = plist_dir / f"com.ascend.schedule.{schedule_name}.plist"
    if biweekly:
        _replace_agent(plist_path, content.encode("utf-8"))
    else:
        plist_path.write_text(content)
    return plist_path


def upgrade_biweekly_plist(name: str, stored: str, rule: str, schedules_dir: Path) -> str:
    """Refresh an existing biweekly agent and return the rule to store."""
    label = f"com.ascend.schedule.{name}"
    path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    if "/" in name:
        return rule
    try:
        mode = path.lstat().st_mode
    except OSError as e:
        # --no-launchd names need not fit in a filesystem component.
        if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
            return rule
        raise
    if not stat.S_ISREG(mode):
        raise ValueError(f"Expected a regular launch agent file at {path}")
    original = path.read_bytes()
    try:
        agent = plistlib.loads(original)
    except ExpatError as e:
        raise ValueError(f"Invalid launch agent at {path}") from e
    if not isinstance(agent, dict) or agent.get("Label") != label:
        raise ValueError(f"Unexpected launch agent at {path}")

    # Ascend's original --biweekly agent contained only Day entries. A
    # matching plain cron agent with both alternatives is already correct.
    intervals = agent.get("StartCalendarInterval", [])
    if not isinstance(intervals, list):
        intervals = [intervals]
    keys = {key for item in intervals if isinstance(item, dict) for key in item}
    if not is_biweekly_rule(stored) and {"Day", "Weekday"} <= keys:
        return stored

    content = _plist_content(name, rule, schedules_dir, biweekly=True).encode("utf-8")
    expected = plistlib.loads(content)
    if stored == rule and all(
        agent.get(key) == expected[key]
        for key in ("ProgramArguments", "EnvironmentVariables", "StartCalendarInterval")
    ):
        return rule

    _replace_agent(path, content)
    # A plist created since login might not be loaded yet. In either case
    # the new agent must load before the stored rule is marked upgraded.
    unload_plist(name)
    if not load_plist(name):
        _replace_agent(path, original)
        raise OSError(f"Could not reload launch agent {label}")
    return rule


def _launchctl(action: str, schedule_name: str) -> bool:
    label = f"com.ascend.schedule.{schedule_name}"
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    if not plist_path.exists():
        return False
    try:
        result = subprocess.run(
            ["launchctl", action, str(plist_path)], capture_output=True, timeout=10,
        )
    except Exception:
        return False
    # Legacy launchctl load/unload can report a failure on stderr and exit 0.
    if isinstance(result.stderr, (bytes, str)) and result.stderr.strip():
        return False
    return result.returncode == 0


def load_plist(schedule_name: str) -> bool:
    """Load a launchd plist. Returns True on success."""
    return _launchctl("load", schedule_name)


def unload_plist(schedule_name: str) -> bool:
    """Unload a launchd plist. Returns True on success."""
    return _launchctl("unload", schedule_name)


def remove_plist(schedule_name: str) -> bool:
    """Unload and remove a launchd plist. Returns True on success."""
    unload_plist(schedule_name)
    label = f"com.ascend.schedule.{schedule_name}"
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    if plist_path.exists():
        plist_path.unlink()
        return True
    return False

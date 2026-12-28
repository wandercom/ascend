"""Workspace time: the configured time zone, "today", and ISO-UTC text."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc


class TimeError(ValueError):
    """A time or time zone the user gave cannot be used."""


def workspace_zone(config: Any = None) -> Optional[tzinfo]:
    """The workspace time zone, or None for the machine's local zone.

    ``config`` is an AscendConfig (or anything with a ``timezone`` attribute);
    when omitted the workspace config is loaded.
    """
    if config is None:
        from ascend.config import load_config
        config = load_config()
    name = (getattr(config, "timezone", "") or "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise TimeError(
            f"configured time zone {name!r} is not a known IANA zone; fix it with "
            "`ascend config set timezone NAME`"
        ) from exc


def to_local(moment: datetime, zone: Optional[tzinfo]) -> datetime:
    """An aware instant expressed in the workspace zone."""
    return moment.astimezone(zone) if zone is not None else moment.astimezone()


def from_local(naive: datetime, zone: Optional[tzinfo]) -> datetime:
    """A naive wall-clock time in the workspace zone, as a UTC instant."""
    local = naive.replace(tzinfo=zone) if zone is not None else naive.astimezone()
    return local.astimezone(UTC)


def local_date(moment: datetime, zone: Optional[tzinfo]) -> date:
    """The calendar day an instant falls on in the workspace zone."""
    return to_local(moment, zone).date()


def day_start(day: date, zone: Optional[tzinfo]) -> datetime:
    """The UTC instant at which a workspace calendar day begins."""
    return from_local(datetime(day.year, day.month, day.day), zone)


def today(config: Any = None) -> date:
    """Today in the workspace zone, by the one clock."""
    from ascend import clock
    return local_date(clock.now(), workspace_zone(config))


def days_ago(days: int, config: Any = None) -> str:
    """ISO date ``days`` calendar days before today (workspace zone)."""
    try:
        return (today(config) - timedelta(days=days)).isoformat()
    except OverflowError:  # further back than the calendar goes
        return date.min.isoformat()


def iso_utc(moment: Optional[datetime]) -> Optional[str]:
    """ISO-8601 text of an instant in UTC (None stays None)."""
    if moment is None:
        return None
    return moment.astimezone(UTC).isoformat()


def parse_instant(text: Any) -> Optional[datetime]:
    """Parse stored or provider ISO-8601 text to an aware UTC instant.

    A value without an offset is taken as UTC. SQLite's ``datetime('now')``
    form (space separator) is accepted. Returns None when it cannot be read.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def parse_since(text: str, zone: Optional[tzinfo]) -> datetime:
    """Parse ``--since TIME`` to a UTC instant.

    An ISO date means the start of that day in the workspace zone. An ISO
    date-time keeps its offset (or ``Z``); without one it is workspace time.
    """
    raw = (text or "").strip()
    try:
        if len(raw) == 10:
            return day_start(date.fromisoformat(raw), zone)
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError as exc:
        raise TimeError(
            f"cannot read --since {text!r}: use YYYY-MM-DD or an ISO date-time"
        ) from exc
    if moment.tzinfo is None:
        return from_local(moment, zone)
    return moment.astimezone(UTC)

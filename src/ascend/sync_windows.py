"""Run windows: where a sync starts and ends, and how a window is cut up.

A window is the half-open span ``[since, until)``. ``until`` is always the run
start. Windows are cut at local midnight so every stored row lies inside one
calendar day of the workspace time zone.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, tzinfo
from typing import Optional

from pydantic import BaseModel

from ascend.worktime import TimeError, day_start, iso_utc, local_date, parse_since

SOURCES = ("github", "linear", "slack", "snapshots")


class Window(BaseModel):
    """Half-open span of time ``[since, until)`` in UTC."""

    since: datetime
    until: datetime

    @property
    def empty(self) -> bool:
        return self.until <= self.since

    def contains(self, moment: Optional[datetime]) -> bool:
        return moment is not None and self.since <= moment < self.until

    def as_json(self) -> dict[str, Optional[str]]:
        return {"since": iso_utc(self.since), "until": iso_utc(self.until)}


class DaySlice(BaseModel):
    """A window fragment lying inside one workspace calendar day."""

    day: date
    window: Window


class WindowRequest(BaseModel):
    """What the user asked for: ``--hours``, ``--since`` or neither."""

    hours: Optional[int] = None
    since: Optional[datetime] = None

    @property
    def explicit(self) -> bool:
        return self.hours is not None or self.since is not None


def read_request(
    hours: Optional[int], since_text: Optional[str], run_start: datetime,
    zone: Optional[tzinfo],
) -> WindowRequest:
    """Validate ``--hours`` / ``--since``. Raises TimeError on a usage error."""
    if hours is not None and since_text is not None:
        raise TimeError("--since and --hours cannot be used together")
    if hours is not None and hours <= 0:
        raise TimeError("--hours must be a positive number of hours")
    since = None
    if since_text is not None:
        since = parse_since(since_text, zone)
        if since > run_start:
            raise TimeError(
                f"--since {since_text!r} is after the run start ({iso_utc(run_start)})"
            )
    return WindowRequest(hours=hours, since=since)


def plan_window(
    request: WindowRequest, watermark: Optional[datetime], run_start: datetime,
    default_hours: int,
) -> Window:
    """The window one source reads in this run.

    ``--since`` and ``--hours`` set the start for this run. Otherwise the
    window starts at the watermark, or ``default_hours`` back when the source
    has never completed. A watermark ahead of the clock gives an empty window.
    """
    if request.since is not None:
        start = request.since
    elif request.hours is not None:
        start = run_start - timedelta(hours=request.hours)
    elif watermark is not None:
        start = min(watermark, run_start)
    else:
        start = run_start - timedelta(hours=int(default_hours))
    return Window(since=start, until=run_start)


def split_by_day(window: Window, zone: Optional[tzinfo]) -> list[DaySlice]:
    """Cut a window at every local midnight it crosses."""
    slices: list[DaySlice] = []
    cursor = window.since
    while cursor < window.until:
        day = local_date(cursor, zone)
        boundary = day_start(day + timedelta(days=1), zone)
        if boundary <= cursor:  # a zone whose midnight does not exist that day
            boundary = cursor + timedelta(hours=1)
        end = min(boundary, window.until)
        slices.append(DaySlice(day=day, window=Window(since=cursor, until=end)))
        cursor = end
    return slices


def subtract(window: Window, covered: list[Window]) -> list[Window]:
    """The parts of ``window`` that no span in ``covered`` overlaps."""
    parts: list[Window] = []
    cursor = window.since
    for span in sorted(covered, key=lambda s: s.since):
        if span.until <= cursor or span.empty:
            continue
        if span.since >= window.until:
            break
        if span.since > cursor:
            parts.append(Window(since=cursor, until=span.since))
        cursor = max(cursor, span.until)
        if cursor >= window.until:
            break
    if cursor < window.until:
        parts.append(Window(since=cursor, until=window.until))
    return parts


def uncovered_slices(
    window: Window, covered: list[Window], zone: Optional[tzinfo],
) -> list[DaySlice]:
    """Day slices of ``window`` with already-covered time removed."""
    result: list[DaySlice] = []
    for piece in split_by_day(window, zone):
        for part in subtract(piece.window, covered):
            result.append(DaySlice(day=piece.day, window=part))
    return result

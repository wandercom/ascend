"""Stored sync state: schema migration, watermarks and covered spans.

Each source keeps one watermark in the workspace database: the end of the
last window it completed. Snapshot rows record the span they cover in
``window_start`` / ``window_end``; rows from before that change have NULL.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Optional

from ascend.sync_windows import SOURCES, Window
from ascend.worktime import iso_utc, local_date, parse_instant

STALE_AFTER_HOURS = 48
WINDOW_SCHEMA_VERSION = 4

_WATERMARK_SQL = """\
CREATE TABLE IF NOT EXISTS sync_watermarks (
    source TEXT PRIMARY KEY,
    watermark TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
)"""


def migrate(conn: sqlite3.Connection) -> None:
    """Bring an existing database up to the windowed-sync schema.

    Runs on every connection. On a database that is already current it is two
    reads and no write. It is a no-op on a database that has not been
    initialized, and it never raises: a database that cannot be altered
    (read-only file, locked) is left as it is, so a command that only reads
    still works. Adds the two nullable window columns (existing rows keep
    NULL) and the watermark table. No stored row is touched.
    """
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(performance_snapshots)")}
        if not columns:
            return
        missing = [c for c in ("window_start", "window_end") if c not in columns]
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sync_watermarks'"
        ).fetchone()
        if not missing and has_table:
            return
        for column in missing:
            conn.execute(f"ALTER TABLE performance_snapshots ADD COLUMN {column} TEXT")
        conn.execute(_WATERMARK_SQL)
        try:
            conn.execute(
                """INSERT INTO schema_version (version) SELECT ?
                   WHERE COALESCE((SELECT MAX(version) FROM schema_version), 0) < ?""",
                (WINDOW_SCHEMA_VERSION, WINDOW_SCHEMA_VERSION),
            )
        except sqlite3.OperationalError:
            pass  # no version table: nothing to record
        conn.commit()
    except sqlite3.Error:
        conn.rollback()


def get_watermark(conn: sqlite3.Connection, source: str) -> Optional[datetime]:
    """The end of the last window ``source`` completed, or None."""
    try:
        row = conn.execute(
            "SELECT watermark FROM sync_watermarks WHERE source = ?", (source,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return parse_instant(row[0]) if row else None


def advance_watermark(conn: sqlite3.Connection, source: str, moment: datetime) -> bool:
    """Move a watermark forwards to ``moment``. Never moves it backwards.

    Returns True when the stored value changed. Does not commit.
    """
    current = get_watermark(conn, source)
    if current is not None and moment <= current:
        return False
    # Another writer can advance after the read. Recheck the UTC ISO values
    # in the write itself, while SQLite holds the write lock.
    cursor = conn.execute(
        """INSERT INTO sync_watermarks (source, watermark) VALUES (?, ?)
           ON CONFLICT(source) DO UPDATE SET
               watermark = excluded.watermark, updated_at = datetime('now')
           WHERE excluded.watermark > sync_watermarks.watermark""",
        (source, iso_utc(moment)),
    )
    return cursor.rowcount == 1


def watermark_health(
    conn: Optional[sqlite3.Connection], now: datetime,
) -> dict[str, dict[str, Any]]:
    """Per-source watermark, its age in hours and whether it is stale."""
    health: dict[str, dict[str, Any]] = {}
    stale_after = timedelta(hours=STALE_AFTER_HOURS)
    for source in SOURCES:
        mark = get_watermark(conn, source) if conn is not None else None
        age = None if mark is None else now - mark
        health[source] = {
            "watermark": iso_utc(mark),
            "age_hours": None if age is None else round(age.total_seconds() / 3600.0, 2),
            "stale": age is not None and age > stale_after,
        }
    return health


def covered_spans_for_write(
    conn: sqlite3.Connection, member_id: int, zone: Optional[tzinfo],
    lookback_hours: int, *, since: datetime,
) -> list[Window]:
    """Reserve the writer before reading coverage. The caller owns the commit."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    return covered_spans(conn, member_id, zone, lookback_hours, since=since)


def covered_spans(
    conn: sqlite3.Connection, member_id: int, zone: Optional[tzinfo],
    lookback_hours: int, *, since: datetime,
) -> list[Window]:
    """Spans of time already stored for one member, from ``since`` onwards.

    Only rows sync wrote (``source = 'sync'``) cover time; rows of any other
    source never stop sync from storing its window.
    A row with a window covers exactly that window. A row from before the
    change (NULL window) is taken to cover the look-back that wrote it: the
    ``lookback_hours`` ending at its ``created_at``. A NULL-window row written
    after its own date was back-filled, and covers that UTC day.
    """
    floor = (local_date(since, zone) - timedelta(days=2)).isoformat()
    rows = conn.execute(
        """SELECT date, created_at, window_start, window_end
           FROM performance_snapshots
           WHERE member_id = ? AND source = 'sync' AND date >= ?""",
        (member_id, floor),
    ).fetchall()
    spans: list[Window] = []
    for row in rows:
        start, end = parse_instant(row["window_start"]), parse_instant(row["window_end"])
        if start is None or end is None:
            start, end = _legacy_span(row["date"], row["created_at"], zone, lookback_hours)
        if start is not None and end is not None and end > since:
            spans.append(Window(since=start, until=end))
    return spans


def _legacy_span(
    day_text: Any, created_text: Any, zone: Optional[tzinfo], lookback_hours: int,
) -> tuple[Optional[datetime], Optional[datetime]]:
    created = parse_instant(created_text)
    if created is not None and local_date(created, zone).isoformat() == day_text:
        return created - timedelta(hours=int(lookback_hours)), created
    try:
        day = datetime.fromisoformat(str(day_text)).replace(tzinfo=timezone.utc)
    except ValueError:
        return None, None
    return day, day + timedelta(days=1)

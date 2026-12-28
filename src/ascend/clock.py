"""The one clock. Sync, doctor and the reports read the time only from here."""

from __future__ import annotations

from datetime import datetime, timezone


def now() -> datetime:
    """Current time as a timezone-aware UTC datetime.

    Callers look this up at call time (``ascend.clock.now()``), so replacing
    this one attribute moves time for every command.
    """
    return datetime.now(timezone.utc)

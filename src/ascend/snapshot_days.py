"""One day is one day: merge a member's snapshot rows per calendar day.

Sync may store several rows for a member on one day (a window that crosses
midnight, a second run, a back-fill). Every reader goes through here so a day
reads the same whether it was stored by one run or by several:

- a day stored as a single row reads exactly as stored;
- a day stored as several rows has event counts summed, each point-in-time
  reading taken from the latest row that carries it, derived figures rebuilt
  from the summed ingredients, a source "observed" only when every row has
  it observed, and the score recomputed from the merged metrics.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

from ascend.integrations.frameworks import _INPUT_SOURCES
from ascend.integrations.github import _percentile
from ascend.integrations.snapshot import _MAX_SCORE, _WEIGHTS

# Describe the moment of a run, not a span of time.
READINGS = ("open_prs", "stale_hours", "rotting_prs", "prs_opened", "issues_in_progress")
# Every observed slice needs its source's event counts for the activity index.
_EVENT_SOURCES = {
    key: source for key, source in _INPUT_SOURCES.items()
    if key in _WEIGHTS and key not in READINGS
}
# Rebuilt from ingredients after merging, never summed.
_DERIVED = ("pr_cycle_p85_hours", "bug_share", "test_ratio", "review_avg_criticality")
_AVAILABILITY_RANK = ("unavailable", "unknown", "skipped", "observed")


def score_of(metrics: Mapping[str, Any]) -> float:
    """The activity index for one set of metrics (absent readings add nothing)."""
    raw = sum((metrics.get(key) or 0) * weight for key, weight in _WEIGHTS.items())
    return min(raw, _MAX_SCORE)


def _parsed(metrics: Any) -> dict[str, Any]:
    if isinstance(metrics, str):
        try:
            metrics = json.loads(metrics) if metrics else {}
        except json.JSONDecodeError:
            metrics = {}
    return dict(metrics) if isinstance(metrics, Mapping) else {}


def _slice_availability(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Check activity counts before another slice's values can hide a gap."""
    marker = metrics.get("source_availability")
    if not isinstance(marker, Mapping):
        return {}
    states = dict(marker)
    for key, source in _EVENT_SOURCES.items():
        value = metrics.get(key)
        if states.get(source) == "observed" and (type(value) is not int or value < 0):
            states[source] = "unknown"
    return states


def _merge_availability(markers: list[Any]) -> dict[str, str]:
    sources = {s for m in markers if isinstance(m, Mapping) for s in m}
    merged: dict[str, str] = {}
    for source in sorted(sources):
        states = [
            m.get(source) if isinstance(m, Mapping) else None for m in markers
        ]
        states = [s if s in _AVAILABILITY_RANK else "unknown" for s in states]
        merged[source] = min(states, key=_AVAILABILITY_RANK.index)
    return merged


def merge_metrics(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Merge the metrics of one day's rows, given oldest first."""
    merged: dict[str, Any] = {}
    for metrics in rows:
        for key, value in metrics.items():
            if key == "source_availability" or key in _DERIVED:
                continue
            if key in READINGS:
                if value is not None:
                    merged[key] = value  # the latest row that carries it wins
            elif key == "pr_cycle_hours":
                merged[key] = list(merged.get(key, [])) + list(value or [])
            elif key in _EVENT_SOURCES or key in ("prod_lines_added", "test_lines_added"):
                # Keep null if no count was reported, without erasing earlier counts.
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    merged[key] = (merged.get(key) or 0) + value
                else:
                    merged.setdefault(key, None)
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                merged[key] = merged.get(key, 0) + value
            else:
                merged[key] = value
    if any("source_availability" in m for m in rows):
        merged["source_availability"] = _merge_availability(
            [_slice_availability(m) for m in rows]
        )

    def latest(key: str) -> Any:
        return next((m[key] for m in reversed(rows) if m.get(key) is not None), 0.0)

    if "pr_cycle_hours" in merged:
        merged["pr_cycle_p85_hours"] = _percentile(merged["pr_cycle_hours"], 85.0)
    elif any("pr_cycle_p85_hours" in m for m in rows):
        merged["pr_cycle_p85_hours"] = latest("pr_cycle_p85_hours")
    if "issues_touched" in merged:
        touched = merged["issues_touched"]
        merged["bug_share"] = (merged.get("bug_issues", 0) / touched) if touched else 0.0
    elif any("bug_share" in m for m in rows):
        merged["bug_share"] = latest("bug_share")
    if (
        "prod_lines_added" in merged
        or "test_lines_added" in merged
        or any("test_ratio" in m for m in rows)
    ):
        tests = merged.get("test_lines_added") or 0
        authored = (merged.get("prod_lines_added") or 0) + tests
        merged["test_ratio"] = round(tests / authored, 3) if authored else 0.0
    if "review_criticality_sum" in merged:
        given = merged.get("reviews_given", 0)
        merged["review_avg_criticality"] = (
            round(merged["review_criticality_sum"] / given, 2) if given else 0.0
        )
    elif any("review_avg_criticality" in m for m in rows):
        merged["review_avg_criticality"] = latest("review_avg_criticality")
    return merged


def merge_days(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Collapse snapshot rows to one entry per member per calendar day.

    Each row needs ``date``, ``metrics`` (JSON text or a dict) and ``score``;
    ``member_id`` separates members when present, and ``id`` orders the rows
    of a day (insertion order). Other columns are carried from the day's
    first row. Entries come back in date order with ``metrics`` parsed.
    """
    days: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
    for position, row in enumerate(rows):
        entry = dict(row)
        entry["metrics"] = _parsed(entry.get("metrics"))
        entry.setdefault("id", position)
        days.setdefault((entry.get("member_id"), entry.get("date")), []).append(entry)
    result: list[dict[str, Any]] = []
    for group in days.values():
        group.sort(key=lambda entry: entry["id"])
        day = dict(group[0])
        if len(group) > 1:
            day["metrics"] = merge_metrics([entry["metrics"] for entry in group])
            day["score"] = score_of(day["metrics"])
        result.append(day)
    result.sort(key=lambda day: (str(day.get("date")), str(day.get("member_id"))))
    return result


def member_days(
    conn: Any, member_id: int, from_date: str, to_date: str | None = None,
) -> list[dict[str, Any]]:
    """One member's days from ``from_date`` (to ``to_date`` when given), oldest first."""
    sql = "SELECT id, date, source, metrics, score FROM performance_snapshots WHERE member_id = ? AND date >= ?"
    params: list[Any] = [member_id, from_date]
    if to_date is not None:
        sql += " AND date <= ?"
        params.append(to_date)
    rows = conn.execute(sql + " ORDER BY date, id", params).fetchall()
    return merge_days(dict(row) for row in rows)


def latest_days(conn: Any, member_id: int, limit: int) -> list[dict[str, Any]]:
    """One member's most recent ``limit`` days with data, newest first."""
    rows = conn.execute(
        """SELECT id, date, source, metrics, score FROM performance_snapshots
           WHERE member_id = ? AND date IN (
               SELECT DISTINCT date FROM performance_snapshots
               WHERE member_id = ? ORDER BY date DESC LIMIT ?)
           ORDER BY date, id""",
        (member_id, member_id, limit),
    ).fetchall()
    return list(reversed(merge_days(dict(row) for row in rows)))


def all_days(conn: Any, from_date: str, to_date: str) -> list[dict[str, Any]]:
    """Every member's days in a date range (each entry carries ``member_id``)."""
    rows = conn.execute(
        """SELECT id, member_id, date, source, metrics, score FROM performance_snapshots
           WHERE date >= ? AND date <= ? ORDER BY date, id""",
        (from_date, to_date),
    ).fetchall()
    return merge_days(dict(row) for row in rows)

"""Legacy `prs_opened` repair: rewrites a stored row only where the fix is provable."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from ascend.integrations import prs_opened_repair as repair
from ascend.integrations.snapshot import activity_score

UTC = timezone.utc
# A normal cron day: rows inserted 16:06:47..16:08:00 UTC, audit entry at 16:08:00.
FIRST = datetime(2026, 11, 10, 16, 6, 47, tzinfo=UTC)
LAST = datetime(2026, 11, 10, 16, 8, 0, tzinfo=UTC)
LOCAL_DATE = FIRST.astimezone().strftime("%Y-%m-%d")


def _legacy_metrics(stock, **extra):
    m = {"commits_count": 0, "prs_opened": stock, "prs_merged": 0, "issues_completed": 0,
         "issues_in_progress": 0, "reviews_given": 0, "coauthored_commits": 0,
         "open_prs": stock}
    m.update(extra)
    return m


def _row(id_, member_id, metrics, *, date=LOCAL_DATE, score=None, source="sync"):
    return {"id": id_, "member_id": member_id, "date": date, "source": source,
            "metrics": metrics, "metrics_json": json.dumps(metrics),
            "score": activity_score(metrics) if score is None else score}


def _window(first=FIRST, ref="first_row_insert"):
    return {LOCAL_DATE: {"ok": True, "since": first - timedelta(hours=24), "until": first,
                         "ref": ref, "full_syncs": 1}}


# ------------------------------------------------------------- resolve_windows

def test_single_clean_cron_run_uses_first_row_insert():
    w = repair.resolve_windows({LOCAL_DATE: (FIRST, LAST)}, {LOCAL_DATE: [LAST]})[LOCAL_DATE]
    assert w["ok"] and w["ref"] == "first_row_insert"
    assert w["until"] == FIRST and w["since"] == FIRST - timedelta(hours=24)


def test_rerun_day_uses_last_full_sync_from_audit():
    """A re-run UPDATEs metrics but leaves created_at — row times are then stale."""
    rerun = LAST + timedelta(hours=6)
    w = repair.resolve_windows({LOCAL_DATE: (FIRST, LAST)}, {LOCAL_DATE: [LAST, rerun]})[LOCAL_DATE]
    assert w["ok"] and w["ref"] == "audit_last_full_sync"
    assert w["until"] == rerun


def test_date_without_any_audited_full_sync_is_unprovable():
    w = repair.resolve_windows({LOCAL_DATE: (FIRST, LAST)}, {})[LOCAL_DATE]
    assert w["ok"] is False


def test_read_full_syncs_ignores_member_scoped_and_other_commands(tmp_path):
    p = tmp_path / "audit.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in [
        {"timestamp": LAST.isoformat(), "command": "sync", "args": {"member": None}},
        {"timestamp": LAST.isoformat(), "command": "sync", "args": {"member": "alice"}},
        {"timestamp": LAST.isoformat(), "command": "sync snapshot"},
        {"timestamp": LAST.isoformat(), "command": "report performance"},
    ]) + "\nnot json\n")
    assert repair.read_full_syncs(p) == {LOCAL_DATE: [LAST]}


# ----------------------------------------------------------------- plan_repair

def test_stale_stock_becomes_zero_flow_and_score_drops_by_exactly_the_stock():
    """The reported shape: 2 PRs open since August, nothing created in the window."""
    row = _row(1, 7, _legacy_metrics(2))
    assert row["score"] == 6.0
    created = {"dev": [(FIRST - timedelta(days=70), "example#21635")]}   # outside the window
    plan = repair.plan_repair([row], _window(), created, {7: "dev"})
    (c,) = plan["changes"]
    assert (c["old_prs_opened"], c["new_prs_opened"]) == (2, 0)
    assert (c["old_score"], c["new_score"]) == (6.0, 0.0)
    m = c["new_metrics"]
    assert m["open_prs"] == 2                                   # stock preserved
    assert m["prs_opened_basis"] == "backfill_created_at"
    assert m["prs_opened_repair"]["legacy_stock"] == 2          # reversible from the row
    assert m["prs_opened_repair"]["legacy_score"] == 6.0


def test_flow_counts_only_prs_created_inside_the_window_half_open():
    since = FIRST - timedelta(hours=24)
    created = {"alice": [
        (since, "a#1"),                              # at since  -> in  [since, until)
        (since - timedelta(seconds=1), "a#2"),       # before    -> out
        (FIRST - timedelta(seconds=1), "a#3"),       # just before until -> in
        (FIRST, "a#4"),                              # at until  -> out
    ]}
    row = _row(1, 1, _legacy_metrics(9, commits_count=4))
    plan = repair.plan_repair([row], _window(), created, {1: "alice"})
    (c,) = plan["changes"]
    assert c["prs"] == ["a#1", "a#3"]
    assert c["new_prs_opened"] == 2
    assert c["new_score"] == 4 * 1 + 2 * 3                    # was 4 + 9*3 = 31
    assert c["old_score"] == 31.0


def test_capped_score_is_recomputed_not_decremented():
    """A score pinned at the 100 cap must be recomputed from metrics, not 100 - 3*stock."""
    row = _row(1, 1, _legacy_metrics(20, commits_count=90))    # raw 150 -> stored 100
    assert row["score"] == 100.0
    plan = repair.plan_repair([row], _window(), {}, {1: "alice"})
    assert plan["changes"][0]["new_score"] == 90.0


def test_p1_row_whose_prs_opened_differs_from_stock_is_left_alone():
    m = _legacy_metrics(5)
    m["prs_opened"] = 3                                        # not provably the stock
    plan = repair.plan_repair([_row(1, 1, m)], _window(), {}, {1: "alice"})
    assert plan["changes"] == [] and plan["skipped"][0]["reason"].startswith("P1 failed")


def test_p2_row_whose_score_is_not_the_pure_function_is_left_alone():
    plan = repair.plan_repair([_row(1, 1, _legacy_metrics(5), score=99.0)], _window(), {}, {1: "a"})
    assert plan["changes"] == [] and plan["skipped"][0]["reason"].startswith("P2 failed")


def test_p3_row_on_a_date_without_a_provable_window_is_left_alone():
    plan = repair.plan_repair([_row(1, 1, _legacy_metrics(5))],
                              {LOCAL_DATE: {"ok": False, "reason": "no full sync"}}, {}, {1: "a"})
    assert plan["changes"] == [] and plan["skipped"][0]["reason"].startswith("P3 failed")


def test_excluded_date_and_non_legacy_rows_are_untouched():
    current = _legacy_metrics(5)
    current["prs_opened_basis"] = "created_in_window"
    computed = {"prs_opened": 4}                               # no open_prs: already a flow
    rows = [_row(1, 1, _legacy_metrics(5)), _row(2, 1, current),
            _row(3, 1, computed, source="computed", score=0.0)]
    plan = repair.plan_repair(rows, _window(), {}, {1: "a"},
                              exclude_dates=frozenset({LOCAL_DATE}))
    assert plan["changes"] == []
    assert plan["not_legacy"] == 2
    assert [s["id"] for s in plan["skipped"]] == [1]


def test_member_without_github_handle_is_not_collected():
    plan = repair.plan_repair([_row(1, 1, _legacy_metrics(0))], _window(), {}, {1: None})
    assert plan["changes"][0]["new_metrics"]["prs_opened_basis"] == "not_collected"


def test_a_repaired_row_is_not_planned_again():
    row = _row(1, 1, _legacy_metrics(2))
    c = repair.plan_repair([row], _window(), {}, {1: "a"})["changes"][0]
    again = repair.plan_repair([_row(1, 1, c["new_metrics"], score=c["new_score"])],
                               _window(), {}, {1: "a"})
    assert again["changes"] == [] and again["not_legacy"] == 1


# ------------------------------------------------------------------ apply_plan

@pytest.fixture
def db(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db", isolation_level=None)
    conn.execute("""CREATE TABLE performance_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT, member_id INTEGER NOT NULL, date TEXT NOT NULL,
        source TEXT NOT NULL, metrics TEXT NOT NULL, score REAL,
        created_at TEXT NOT NULL DEFAULT (datetime('now')))""")
    legacy = _legacy_metrics(2)
    other = {"prs_opened": 4}
    conn.execute("INSERT INTO performance_snapshots (member_id,date,source,metrics,score,created_at)"
                 " VALUES (1,?,?,?,?,?)", (LOCAL_DATE, "sync", json.dumps(legacy), 6.0, "2026-11-10 16:06:47"))
    conn.execute("INSERT INTO performance_snapshots (member_id,date,source,metrics,score,created_at)"
                 " VALUES (1,'2026-08-01','computed',?,NULL,'2026-09-01 00:00:00')", (json.dumps(other),))
    yield conn
    conn.close()


def _snapshot_all(conn):
    return conn.execute("SELECT id, member_id, date, source, metrics, score, created_at "
                        "FROM performance_snapshots ORDER BY id").fetchall()


def test_apply_rewrites_only_planned_rows(db):
    before = _snapshot_all(db)
    rows = repair.load_rows(db)
    plan = repair.plan_repair(rows, _window(), {}, {1: "alice"})
    result = repair.apply_plan(db, plan)
    after = _snapshot_all(db)
    assert result["rows_updated"] == 1
    assert after[1] == before[1]                                # computed row byte-identical
    m = json.loads(after[0][4])
    assert (m["prs_opened"], m["open_prs"], after[0][5]) == (0, 2, 0.0)
    assert after[0][6] == before[0][6]                          # created_at untouched


def test_apply_rolls_back_everything_if_a_row_changed_since_planning(db):
    rows = repair.load_rows(db)
    plan = repair.plan_repair(rows, _window(), {}, {1: "alice"})
    db.execute("UPDATE performance_snapshots SET metrics = ? WHERE id = 1",
               (json.dumps(_legacy_metrics(3)),))               # concurrent writer
    before = _snapshot_all(db)
    with pytest.raises(RuntimeError, match="changed since planning"):
        repair.apply_plan(db, plan)
    assert _snapshot_all(db) == before

"""`prs_opened` is a FLOW (PRs created in the window), never the open-PR STOCK.

Regression for the defect found 2026-11-11: the daily sync stored
``len(open PRs)`` as ``prs_opened`` and weighted it x3 into the activity index
every day. Two PRs left open since August scored 6.0/day indefinitely, which
kept an inactive person at "On Track" and out of every low-activity view.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from ascend.db import init_db

SINCE = datetime(2026, 11, 10, 16, 0, tzinfo=timezone.utc)
UNTIL = SINCE + timedelta(hours=24)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("ASCEND_HOME", str(tmp_path))
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    from ascend.integrations.github import clear_pr_cache
    clear_pr_cache()
    yield tmp_path
    clear_pr_cache()


def _gh_pr(number, created, *, state="OPEN", merged=None, updated=None, author="alice"):
    """A PR as `gh pr list --json` emits it."""
    return {
        "number": number, "title": f"PR {number}", "author": {"login": author},
        "state": state, "createdAt": created, "updatedAt": updated or created,
        "mergedAt": merged, "reviewDecision": "", "latestReviews": [],
        "url": f"https://github.com/org/repo/pull/{number}",
    }


def _conn(tmp_path):
    conn = init_db(tmp_path / "ascend.db")
    conn.execute("INSERT INTO members (name, github, status) VALUES ('Alice', 'alice', 'active')")
    conn.commit()
    return conn


def _snapshot(tmp_path, gh_data, *, github="alice"):
    from ascend.config import AscendConfig
    from ascend.integrations.snapshot import take_snapshot
    conn = _conn(tmp_path)
    with patch("ascend.integrations.github.fetch_member_github", return_value=gh_data):
        result = take_snapshot(1, "Alice", github, conn, AscendConfig(), since=SINCE, until=UNTIL)
    row = conn.execute("SELECT metrics, score FROM performance_snapshots").fetchone()
    conn.close()
    return result, json.loads(row["metrics"]), row["score"]


# --------------------------------------------------------------- take_snapshot

def test_stale_open_prs_are_stock_and_score_nothing(isolated_home):
    """THE regression: 2 PRs open since August, nothing done today -> score 0."""
    stale = [
        {"number": 21635, "created_at": "2026-08-31T15:00:00Z", "updated_at": "2026-08-31T15:00:00Z"},
        {"number": 162, "created_at": "2026-07-28T15:00:00Z", "updated_at": "2026-07-28T15:00:00Z"},
    ]
    gh = {"error": None, "commits": [], "prs": {"open": stale, "merged": [], "opened": []}}
    result, stored, score = _snapshot(isolated_home, gh)
    assert stored["prs_opened"] == 0          # was 2 before the fix
    assert stored["open_prs"] == 2            # the stock is still recorded...
    assert score == 0.0                       # ...but earns nothing (was 6.0/day)
    assert result["score"] == 0.0
    assert stored["prs_opened_basis"] == "created_in_window"


def test_prs_opened_counts_prs_created_in_window_in_any_state(isolated_home):
    opened = [
        {"number": 1, "state": "OPEN", "created_at": "2026-11-11T01:00:00Z"},
        {"number": 2, "state": "MERGED", "created_at": "2026-11-11T02:00:00Z"},
        {"number": 3, "state": "CLOSED", "created_at": "2026-11-11T03:00:00Z"},
    ]
    gh = {"error": None, "commits": [],
          "prs": {"open": [opened[0]], "merged": [opened[1]], "opened": opened}}
    _, stored, score = _snapshot(isolated_home, gh)
    assert stored["prs_opened"] == 3
    assert stored["open_prs"] == 1
    assert stored["prs_merged"] == 1
    assert score == 3 * 3 + 1 * 5


def test_incomplete_created_list_is_marked_a_lower_bound(isolated_home):
    gh = {"error": None, "commits": [], "prs_opened_complete": False,
          "prs": {"open": [], "merged": [], "opened": [{"number": 1}]}}
    _, stored, _ = _snapshot(isolated_home, gh)
    assert stored["prs_opened"] == 1
    assert stored["prs_opened_basis"] == "created_in_window_lower_bound"


def test_collector_without_created_list_derives_from_prs_in_hand(isolated_home):
    """An older-shaped payload (no `opened`) must not fall back to the stock."""
    gh = {"error": None, "commits": [], "prs": {
        "open": [{"number": 1, "created_at": "2026-08-01T00:00:00Z"},     # old: stock only
                 {"number": 2, "created_at": "2026-11-11T05:00:00Z"}],    # created in window
        "merged": [{"number": 3, "created_at": "2026-11-11T06:00:00Z"}],  # created in window
    }}
    _, stored, _ = _snapshot(isolated_home, gh)
    assert stored["prs_opened"] == 2
    assert stored["open_prs"] == 2
    assert stored["prs_opened_basis"] == "created_in_window_lower_bound"


def test_member_without_github_is_not_collected_not_an_exact_zero(isolated_home):
    _, stored, score = _snapshot(isolated_home, {}, github=None)
    assert stored["prs_opened"] == 0
    assert stored["prs_opened_basis"] == "not_collected"
    assert score == 0.0


def test_github_error_is_not_collected(isolated_home):
    _, stored, _ = _snapshot(isolated_home, {"error": "boom"})
    assert stored["prs_opened_basis"] == "not_collected"


# ------------------------------------------------------------------- fetch_prs

def _run_fetch(side_effect, since=SINCE, until=None):
    from ascend.integrations.github import fetch_prs
    with patch("ascend.integrations.github._run_cmd") as cmd:
        cmd.side_effect = side_effect
        return fetch_prs("org/repo", since, until=until), cmd


def test_fetch_prs_separates_open_stock_from_created_flow():
    old_open = _gh_pr(1, "2026-08-31T15:00:00Z")
    new_open = _gh_pr(2, "2026-11-11T01:00:00Z")
    new_closed = _gh_pr(3, "2026-11-11T02:00:00Z", state="CLOSED")
    result, cmd = _run_fetch([
        (json.dumps([new_open, old_open]), "", 0),                # open (stock)
        ("[]", "", 0),                                            # merged
        (json.dumps([new_closed, new_open, old_open]), "", 0),    # created, any state
    ])
    assert sorted(pr["number"] for pr in result["open"]) == [1, 2]
    # Created in window: the still-open one AND the closed-unmerged one; not the old one.
    assert sorted(pr["number"] for pr in result["opened"]) == [2, 3]
    assert result["opened_complete"] is True
    created_cmd = cmd.call_args_list[2].args[0]
    assert "all" in created_cmd and "--search" not in created_cmd


def test_fetch_prs_open_stock_is_not_truncated_at_100():
    _, cmd = _run_fetch([("[]", "", 0), ("[]", "", 0), ("[]", "", 0)])
    open_cmd = cmd.call_args_list[0].args[0]
    assert open_cmd[open_cmd.index("--limit") + 1] == "1000"


def test_fetch_prs_respects_until_for_created_flow():
    inside = _gh_pr(1, "2026-11-10T20:00:00Z")
    after = _gh_pr(2, "2026-11-12T20:00:00Z")
    result, _ = _run_fetch(
        [("[]", "", 0), ("[]", "", 0), (json.dumps([after, inside]), "", 0)], until=UNTIL,
    )
    assert [pr["number"] for pr in result["opened"]] == [1]


def test_fetch_prs_created_query_failure_falls_back_to_lower_bound():
    new_open = _gh_pr(2, "2026-11-11T01:00:00Z")
    result, _ = _run_fetch([
        (json.dumps([new_open, _gh_pr(1, "2026-08-31T15:00:00Z")]), "", 0),
        ("[]", "", 0),
        ("", "HTTP 502", 1),
    ])
    assert [pr["number"] for pr in result["opened"]] == [2]
    assert result["opened_complete"] is False


def test_fetch_prs_grows_page_until_it_reaches_window_start():
    """A full first page that never reaches `since` is truncated, not complete."""
    busy = [_gh_pr(1000 - i, "2026-11-11T05:00:00Z") for i in range(100)]   # all in window
    full = busy + [_gh_pr(900 - i, "2026-11-11T04:00:00Z") for i in range(50)] \
        + [_gh_pr(1, "2026-11-01T00:00:00Z")]                               # reaches past since
    result, cmd = _run_fetch([
        ("[]", "", 0), ("[]", "", 0),
        (json.dumps(busy), "", 0),      # limit 100: full page, oldest still >= since
        (json.dumps(full), "", 0),      # limit 400: reaches back before since
    ])
    assert len(result["opened"]) == 150
    assert result["opened_complete"] is True
    limits = [c.args[0][c.args[0].index("--limit") + 1] for c in cmd.call_args_list[2:]]
    assert limits == ["100", "400"]


def test_fetch_prs_cache_refilters_created_flow_per_window():
    day1 = _gh_pr(1, "2026-11-10T20:00:00Z")
    day0 = _gh_pr(2, "2026-11-09T20:00:00Z")
    from ascend.integrations.github import fetch_prs
    with patch("ascend.integrations.github._run_cmd") as cmd:
        cmd.side_effect = [("[]", "", 0), ("[]", "", 0), (json.dumps([day1, day0]), "", 0)]
        first = fetch_prs("org/repo", SINCE - timedelta(days=2))
        second = fetch_prs("org/repo", SINCE, until=UNTIL)       # served from cache
        assert cmd.call_count == 3
    assert sorted(pr["number"] for pr in first["opened"]) == [1, 2]
    assert [pr["number"] for pr in second["opened"]] == [1]


def test_fetch_all_github_distributes_opened_to_authors(tmp_path):
    from ascend.integrations.github import fetch_all_github
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    pr_result = {
        "error": None, "open": [], "merged": [], "opened_complete": True,
        "opened": [{"number": 1, "author": "alice"}, {"number": 2, "author": "bob"},
                   {"number": 3, "author": "stranger"}],
    }
    with patch("ascend.integrations.github.fetch_prs", return_value=pr_result), \
         patch("ascend.integrations.github._run_cmd", return_value=("", "", 1)):
        out = fetch_all_github(
            [{"github": "alice"}, {"github": "bob"}], str(tmp_path), "org", SINCE, skip_fetch=True,
        )
    assert [pr["number"] for pr in out["alice"]["prs"]["opened"]] == [1]
    assert [pr["number"] for pr in out["bob"]["prs"]["opened"]] == [2]
    assert out["alice"]["prs_opened_complete"] is True


# ---------------------------------------------------------- flow metrics shape

def test_flow_metrics_read_the_parsed_snake_case_shape():
    """Production passes `_parse_pr_list` output; only camelCase used to be read,
    so stale_hours / rotting_prs / cycle time were 0 in every stored snapshot."""
    from ascend.integrations.github import _parse_pr_list, compute_flow_metrics
    now = datetime(2026, 11, 11, 16, 0, tzinfo=timezone.utc)
    open_prs = _parse_pr_list(json.dumps([
        _gh_pr(1, "2026-08-31T16:00:00Z", updated="2026-11-01T16:00:00Z"),   # idle 10d
        _gh_pr(2, "2026-11-11T10:00:00Z", updated="2026-11-11T10:00:00Z"),   # idle 6h
    ]))
    merged = _parse_pr_list(json.dumps([
        _gh_pr(3, "2026-11-10T16:00:00Z", state="MERGED", merged="2026-11-11T04:00:00Z"),
    ]))
    out = compute_flow_metrics({"open": open_prs, "merged": merged}, now=now)
    assert out["open_prs"] == 2
    assert out["rotting_prs"] == 1
    assert out["stale_hours"] == pytest.approx(240.0 + 6.0)
    assert out["pr_cycle_p85_hours"] == pytest.approx(12.0)


# ------------------------------------------------------------------ read side

def test_prs_opened_flow_classifies_rows():
    from ascend.integrations.snapshot import is_legacy_open_stock, prs_opened_flow
    legacy = {"prs_opened": 7, "open_prs": 7}
    repaired = {"prs_opened": 1, "open_prs": 7, "prs_opened_basis": "backfill_created_at"}
    current = {"prs_opened": 2, "open_prs": 7, "prs_opened_basis": "created_in_window"}
    computed = {"prs_opened": 4}  # pre-September `computed` rows: already a flow
    assert is_legacy_open_stock(legacy, "sync") and prs_opened_flow(legacy, "sync") == 0
    assert is_legacy_open_stock(legacy) and prs_opened_flow(legacy) == 0   # source unknown
    assert prs_opened_flow(repaired, "sync") == 1
    assert prs_opened_flow(current, "sync") == 2
    assert not is_legacy_open_stock(computed, "computed")
    assert prs_opened_flow(computed, "computed") == 4
    assert prs_opened_flow(computed) == 4


def test_aggregate_sums_flow_and_never_sums_stock():
    from ascend.commands.report import _aggregate_metrics
    basis = {"prs_opened_basis": "created_in_window"}
    snaps = [
        {"date": "2026-11-09", "source": "sync", "metrics": {"prs_opened": 1, "open_prs": 9, **basis}},
        {"date": "2026-11-10", "source": "sync", "metrics": {"prs_opened": 2, "open_prs": 8, **basis}},
        {"date": "2026-11-11", "source": "sync", "metrics": {"prs_opened": 0, "open_prs": 7, **basis}},
    ]
    totals = _aggregate_metrics(snaps)
    assert totals["prs_opened"] == 3      # flow: summed
    assert totals["open_prs"] == 7        # stock: latest level, not 24 and not max 9


def test_aggregate_ignores_unrepaired_legacy_stock_as_flow():
    """60 days of 2 stale open PRs must read 'PRs opened: 0', not 2 (max) or 120 (sum)."""
    from ascend.commands.report import _aggregate_metrics
    snaps = [{"date": f"2026-10-{d:02d}", "source": "sync",
              "metrics": {"prs_opened": 2, "open_prs": 2}} for d in range(1, 31)]
    totals = _aggregate_metrics(snaps)
    assert totals["prs_opened"] == 0
    assert totals["open_prs"] == 2


def test_aggregate_keeps_computed_history_flow():
    from ascend.commands.report import _aggregate_metrics
    snaps = [{"date": "2026-08-01", "source": "computed", "metrics": {"prs_opened": 2}},
             {"date": "2026-08-02", "source": "computed", "metrics": {"prs_opened": 3}}]
    assert _aggregate_metrics(snaps)["prs_opened"] == 5


def test_null_scores_do_not_crash_report_helpers():
    """`computed` rows store score NULL; `report-performance --days 90` raised TypeError."""
    from ascend.commands.report import _avg_score, _member_status
    today = datetime.now().strftime("%Y-%m-%d")
    snaps = [{"date": today, "score": None}, {"date": today, "score": 20.0},
             {"date": today, "score": 10.0}]
    assert _avg_score(snaps) == 15.0          # averaged over scored rows only
    assert _avg_score([{"date": today, "score": None}]) == 0
    assert _avg_score([]) == 0
    assert _member_status(snaps, []) in {"Active", "On Track", "Quiet"}


# ------------------------------------------------- repo identity / double counting

@pytest.mark.parametrize("remote,expected", [
    ("https://github.com/exampleorg/app.example.com.git", "exampleorg/app.example.com"),
    ("git@github.com:exampleorg/distribution.git", "exampleorg/distribution"),
    ("git@github.com-work:exampleorg/service-live.git", "exampleorg/service-live"),   # ssh host alias
    ("https://x-access-token:SECRET@github.com/exampleorg/app.example.com.git", "exampleorg/app.example.com"),
    ("https://github.com/ExampleOrg/event", "exampleorg/event"),                        # org case-insensitive
    ("git@github.com:someone-else/fork.git", None),                                   # not this org
])
def test_repo_slug_comes_from_origin_remote_not_directory_name(tmp_path, remote, expected):
    from ascend.integrations.github import _repo_slug_for
    with patch("ascend.integrations.github._run_cmd", return_value=(remote + "\n", "", 0)):
        assert _repo_slug_for(tmp_path / "dist", "exampleorg") == expected


def test_repo_slug_falls_back_to_directory_name_without_an_origin(tmp_path):
    from ascend.integrations.github import _repo_slug_for
    with patch("ascend.integrations.github._run_cmd", return_value=("", "no such remote", 2)):
        assert _repo_slug_for(tmp_path / "example", "exampleorg") == "exampleorg/example"


def _fake_run_cmd(remotes):
    """`git remote get-url origin` answers from `remotes[dirname]`; everything else fails."""
    def run(cmd, **_kw):
        if cmd[:1] == ["git"] and cmd[-3:] == ["remote", "get-url", "origin"]:
            name = cmd[2].rsplit("/", 1)[-1]
            return (remotes[name] + "\n", "", 0) if name in remotes else ("", "", 2)
        return ("", "", 1)
    return run


def test_pr_reached_through_a_renamed_clone_and_its_new_name_counts_once(tmp_path):
    """`next.os.example.com` was renamed to `app.example.com`; both are cloned locally and
    gh follows the redirect, so every PR came back twice (and scored twice)."""
    from ascend.integrations.github import fetch_all_github
    for d in ("app.example.com", "next.os.example.com"):
        (tmp_path / d / ".git").mkdir(parents=True)
    url = "https://github.com/exampleorg/app.example.com/pull/1796"
    pr = {"number": 1796, "author": "alice", "url": url, "reviewers": []}
    pr_result = {"error": None, "open": [pr], "merged": [pr], "opened": [pr], "opened_complete": True}
    remotes = {"app.example.com": "https://github.com/exampleorg/app.example.com.git",
               "next.os.example.com": "https://github.com/exampleorg/next.os.example.com.git"}
    with patch("ascend.integrations.github.fetch_prs", return_value=pr_result) as fp, \
         patch("ascend.integrations.github._run_cmd", side_effect=_fake_run_cmd(remotes)):
        out = fetch_all_github([{"github": "alice"}], str(tmp_path), "exampleorg", SINCE, skip_fetch=True)
    assert fp.call_count == 2                       # different slugs: both are listed...
    prs = out["alice"]["prs"]
    assert (len(prs["open"]), len(prs["merged"]), len(prs["opened"])) == (1, 1, 1)   # ...counted once
    assert out["alice"]["prs_merged_total"] == 1


def test_two_clones_of_the_same_repo_are_listed_once(tmp_path):
    from ascend.integrations.github import fetch_all_github
    for d in ("event", "events"):
        (tmp_path / d / ".git").mkdir(parents=True)
    pr = {"number": 5, "author": "alice", "url": "https://github.com/exampleorg/event/pull/5"}
    pr_result = {"error": None, "open": [], "merged": [], "opened": [pr], "opened_complete": True}
    same = "https://github.com/exampleorg/event.git"
    with patch("ascend.integrations.github.fetch_prs", return_value=pr_result) as fp, \
         patch("ascend.integrations.github._run_cmd", side_effect=_fake_run_cmd({"event": same, "events": same})):
        out = fetch_all_github([{"github": "alice"}], str(tmp_path), "exampleorg", SINCE, skip_fetch=True)
    assert fp.call_count == 1
    assert len(out["alice"]["prs"]["opened"]) == 1


def test_clone_named_differently_from_its_repo_is_collected_under_the_real_name(tmp_path):
    """`dist` is a clone of `distribution`; `exampleorg/dist` 404s, so it was never collected."""
    from ascend.integrations.github import fetch_all_github
    (tmp_path / "dist" / ".git").mkdir(parents=True)
    pr_result = {"error": None, "open": [], "merged": [], "opened": [], "opened_complete": True}
    with patch("ascend.integrations.github.fetch_prs", return_value=pr_result) as fp, \
         patch("ascend.integrations.github._run_cmd",
               side_effect=_fake_run_cmd({"dist": "git@github.com:exampleorg/distribution.git"})):
        fetch_all_github([{"github": "alice"}], str(tmp_path), "exampleorg", SINCE, skip_fetch=True)
    assert fp.call_args.args[0] == "exampleorg/distribution"


def test_clone_of_another_owners_repo_is_not_queried_as_an_org_repo(tmp_path):
    from ascend.integrations.github import fetch_all_github
    (tmp_path / "fork" / ".git").mkdir(parents=True)
    with patch("ascend.integrations.github.fetch_prs") as fp, \
         patch("ascend.integrations.github._run_cmd",
               side_effect=_fake_run_cmd({"fork": "git@github.com:someone/fork.git"})):
        fetch_all_github([{"github": "alice"}], str(tmp_path), "exampleorg", SINCE, skip_fetch=True)
    assert fp.call_count == 0


def test_directory_that_is_not_an_org_repo_is_an_error_not_an_incomplete_flow():
    """`discount` / `example-fx` are local dirs with no repo in the org. The merged
    SEARCH returns rc 0 with nothing for them, so they used to pass as healthy and
    then flag every member's prs_opened as a lower bound (seen live 2026-11-11)."""
    unresolved = "GraphQL: Could not resolve to a Repository with the name 'org/ghost'. (repository)"
    result, cmd = _run_fetch([
        ("", unresolved, 1),      # open list: repo does not exist
        ("[]", "", 0),            # merged search: "succeeds" with zero results
    ])
    assert result["error"] and "Could not resolve" in result["error"]
    assert result["opened"] == [] and result["open"] == []
    assert cmd.call_count == 2    # no created-list query for a non-repo


def test_non_repo_directory_does_not_downgrade_everyone_to_lower_bound(tmp_path):
    from ascend.integrations.github import fetch_all_github
    for d in ("ghost", "real"):
        (tmp_path / d / ".git").mkdir(parents=True)
    ok = {"error": None, "open": [], "merged": [], "opened_complete": True,
          "opened": [{"number": 1, "author": "alice", "url": "https://github.com/org/real/pull/1"}]}
    err = {"error": "Could not resolve to a Repository", "open": [], "merged": [],
           "opened": [], "opened_complete": False}
    with patch("ascend.integrations.github.fetch_prs",
               side_effect=lambda slug, since, until=None: err if slug.endswith("ghost") else ok), \
         patch("ascend.integrations.github._run_cmd", return_value=("", "", 2)):
        out = fetch_all_github([{"github": "alice"}], str(tmp_path), "org", SINCE, skip_fetch=True)
    assert out["alice"]["prs_opened_complete"] is True
    assert len(out["alice"]["prs"]["opened"]) == 1

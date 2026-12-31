"""Offline dashboard rankings and roster disclosures (ANALYSIS_STANDARD.md §5)."""

import json
import re
from contextlib import closing

import pytest

from ascend.db import init_db
from tests.test_reports import (
    _add_meeting,
    _add_meeting_item,
    _add_snapshot,
    _capture,
    _capture_json,
    isolated_home as isolated_home,
)

DAY = "2026-06-16"
NEXT_DAY = "2026-06-17"
DASHBOARD = ["report", "dashboard", "--from", DAY, "--to", NEXT_DAY]


def _seed(home, *members):
    with closing(init_db(home / "ascend.db")) as conn:
        conn.executemany(
            "INSERT INTO members (id, name, title, status) VALUES (?, ?, ?, ?)",
            [row[:4] for row in members],
        )
        conn.commit()
    for member_id, _, _, _, score in members:
        if score is not None:
            _add_snapshot(home, member_id, DAY, {"commits_count": score}, score)


def _json_rows(value, label=""):
    """Keep each roster entry with its labels without prescribing new JSON keys."""
    if isinstance(value, dict) and "member" not in value and "name" not in value:
        for key, item in value.items():
            if key != "member_rankings":
                yield from _json_rows(item, f"{label} {key}")
    elif isinstance(value, list):
        for item in value:
            yield label, item
    else:
        yield label, value


def _text_rows(output):
    heading = ""
    headers = []
    for line in output.splitlines():
        if line.startswith(("#", "**")):
            heading = line
        if line.startswith("|"):
            cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip("|"))]
            if not headers:
                headers = cells
            else:
                # Retain the distinction between zero snapshots and a score of zero.
                yield heading, dict(zip(headers, cells, strict=True))
                continue
        else:
            headers = []
        yield heading, line


def _rankings(output):
    return [
        str(row) for heading, row in _text_rows(output)
        if re.match(r"^#+ (eligible )?(member )?rankings\b", heading, re.I)
    ]


def _ranking_cells(output):
    return [
        row for heading, row in _text_rows(output)
        if heading == "## Member Rankings" and isinstance(row, dict) and row["ID"].strip("-")
    ]


def _numbers(line):
    return [float(n) for n in re.findall(r"\d+(?:\.\d+)?", line)]


def _words(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value).lower())


def _details(data, output, name, reason=None):
    """Check the member's own roster entries in both formats, including any reason."""
    for mode, rows in (("JSON", _json_rows(data)), ("text", _text_rows(output))):
        mentions = []
        for label, row in rows:
            entry = f"{label} {row}"
            if name not in entry:
                continue
            if reason is None:
                assert not re.search(r"\b(excluded|exclusions|ineligible)\b", _words(label))
                assert not re.search(r"\beligible false\b", _words(row))
            else:
                assert not re.search(r"\beligible\b", _words(label))
                # A title or status must not mask an incorrect reason in the same row.
                if isinstance(row, dict):
                    reasons = [v for k, v in row.items() if "reason" in k.lower()]
                    if reasons:
                        assert re.search(reason, _words(reasons))
            mentions.append(entry)
        assert mentions, f"Missing {mode} roster entry for {name}"
        yield _words(" ".join(mentions))


def _check_exclusion(ranked, name, reason):
    data = _capture_json(DASHBOARD)
    output = _capture(DASHBOARD)
    assert [(r["member"], r["avg_score"]) for r in data["member_rankings"]] == ranked
    rankings = _rankings(output)
    assert all(name not in line for line in rankings)
    assert [
        (row["ID"], row["Member"], float(row["Avg Activity"]))
        for row in _ranking_cells(output)
    ] == [
        (str(row["member_id"]), row["member"], row["avg_score"])
        for row in data["member_rankings"]
    ]
    for member, score in ranked:
        assert any(member in line and score in _numbers(line) for line in rankings)
        for detail in _details(data, output, member):
            assert re.search(r"\beligible\b", detail)
    for detail in _details(data, output, name, reason):
        assert re.search(r"\b(exclu\w*|ineligible|eligible false)\b", detail)
        assert re.search(reason, detail)
    return data, output


def test_engineering_manager_is_excluded_despite_higher_score(isolated_home) -> None:
    _seed(
        isolated_home,
        (1, "Tavi", "Engineer", "active", 8),
        (2, "Sela", "Engineering Manager", "active", 90),
    )
    _check_exclusion([("Tavi", 8)], "Sela", r"\b((?<!product )manager|em)\b")


@pytest.mark.parametrize("name", ["Lumo", "Oren"])
def test_product_manager_exclusions(isolated_home, name) -> None:
    _seed(
        isolated_home,
        (1, "Lumo", "Product Manager", "active", 42),
        (2, "Oren", "PM", "active", 36),
        (3, "Fera", "Engineer", "active", 12),
    )
    _check_exclusion([("Fera", 12)], name, r"\b(product manager|pm)\b")


@pytest.mark.parametrize(("name", "reason"), [
    ("Nilo", r"\b(qa|quality assurance)\b"),
    ("Varo", r"\bintern\b"),
], ids=["qa", "intern"])
def test_qa_and_intern_exclusions_keep_internal_tools(isolated_home, name, reason) -> None:
    _seed(
        isolated_home,
        (1, "Nilo", "QA Engineer", "active", 34),
        (2, "Varo", "Engineering Intern", "active", 23),
        (3, "Rumi", "Internal Tools Engineer", "active", 11),
    )
    _check_exclusion([("Rumi", 11)], name, reason)


def test_inactive_engineer_with_stored_score_is_excluded(isolated_home) -> None:
    _seed(isolated_home, (1, "Zeri", "Engineer", "inactive", 75))
    _check_exclusion([], "Zeri", r"\b(inactive|departed|not active|non active|status)\b")


@pytest.mark.parametrize("status", [
    "pip", "needs_attention", " PiP ", "NEEDS_ATTENTION", "Needs Attention", "needs-attention",
    "P.I.P.", "On improvement plan",
])
def test_coaching_status_is_private_and_does_not_exclude_engineers(isolated_home, status) -> None:
    _seed(
        isolated_home,
        (1, "Tavi", "Engineer", status, 8),
        (2, "Sela", "Engineering Manager", status, 90),
        (3, "Rumi", None, "active", 6),
    )
    data, output = _check_exclusion([("Tavi", 8), ("Rumi", 6)], "Sela", r"\bengineering manager\b")
    for rendered in (json.dumps(data), output):
        assert not re.search(r"\b(pip|needs attention)\b", _words(rendered))
        assert status.strip().casefold() not in rendered.casefold()
    assert data["active_members"] == 1
    assert data["total_commits"] == 104


def test_unknown_status_is_not_echoed_or_treated_as_active(isolated_home) -> None:
    _seed(
        isolated_home,
        (1, "Ren", "Engineer", "private\nnote", 13),
        (2, "Tavi", "", " Active ", 8),
    )
    data, output = _check_exclusion([("Tavi", 8)], "Ren", r"\bstatus\b")
    assert "private" not in output
    assert "private" not in json.dumps(data)


@pytest.mark.parametrize(("title", "reason"), [
    ("Engineering Team Manager", r"\bengineering manager\b"),
    ("Manager, Product", r"\bproduct manager\b"),
    ("Q.A. Engineer", r"\bqa\b"),
    ("Senior ENG-Team Mgr.", r"\bengineering manager\b"),
    ("Mgr. of Product", r"\bproduct manager\b"),
    ("P.M.", r"\bpm\b"),
    ("E.M.", r"\bem\b|\bengineering manager\b"),
])
def test_explicit_role_variants(isolated_home, title, reason) -> None:
    _seed(
        isolated_home,
        (1, "Ari", title, "active", 41),
        (2, "Fera", "Product Engineer", "active", 12),
    )
    _check_exclusion([("Fera", 12)], "Ari", reason)


@pytest.mark.parametrize("title", [
    "Engineering Intern", "Intern Engineer", "Intern, Platform", "Software Engineer Intern II",
    "Intern Backend Engineer", "Intern SWE", "Engineering Intern   -   Platform",
])
def test_intern_mentor_is_not_an_intern(isolated_home, title) -> None:
    _seed(
        isolated_home,
        (1, "Rumi", "Software Engineer, Intern Mentor", "active", 11),
        (2, "Varo", title, "active", 23),
        (3, "Neri", "Intern Mentor & Software Engineer", "active", 7),
    )
    _check_exclusion([("Rumi", 11), ("Neri", 7)], "Varo", r"\bintern\b")


@pytest.mark.parametrize(("second_day", "expected"), [
    (False, [(28, 19), (21, 7)]),
    (True, [(21, 20), (28, 9.5)]),
], ids=["one-day", "two-days"])
def test_same_name_rankings_keep_each_id_and_average(isolated_home, second_day, expected) -> None:
    _seed(
        isolated_home,
        (21, "Sora Vale", "Engineer", "active", 7),
        (28, "Sora Vale", "Engineer", "active", 19),
    )
    if second_day:
        _add_snapshot(isolated_home, 21, NEXT_DAY, {"commits_count": 33}, 33)
        _add_snapshot(isolated_home, 28, NEXT_DAY, {"commits_count": 0}, 0)
    rows = _capture_json(DASHBOARD)["member_rankings"]
    assert [
        (row["member"], row.get("member_id", row.get("id")), row["avg_score"])
        for row in rows
    ] == [("Sora Vale", member_id, score) for member_id, score in expected]

    output = _capture(DASHBOARD)
    lines = [line for line in _rankings(output) if "Sora Vale" in line]
    assert len(lines) == 2
    for line, (member_id, score) in zip(lines, expected, strict=True):
        assert member_id in _numbers(line)
        assert score in _numbers(line)
    assert [
        (row["ID"], row["Member"], float(row["Avg Activity"]))
        for row in _ranking_cells(output)
    ] == [(str(member_id), "Sora Vale", score) for member_id, score in expected]


def test_multiline_names_stay_with_their_ids_in_text(isolated_home) -> None:
    _seed(
        isolated_home,
        (1, "Sora\nVale", "Engineer", "active", 7),
        (2, "Sela\r\nMoon", "Engineering Manager", "active", 90),
        (3, "Kiri\u2028Lake", "Engineer", "active", None),
        (4, "Tavi", "Engineer", "active", 8),
    )
    data = _capture_json(DASHBOARD)
    assert data["member_rankings"][1]["member"] == "Sora\nVale"
    assert data["excluded_members"][0]["member"] == "Sela\r\nMoon"
    assert data["eligible_members"][0]["member"] == "Kiri\u2028Lake"
    output = _capture(DASHBOARD)
    lines = output.splitlines()
    assert "- Sora Vale (ID 1)" in lines
    assert "- Sela Moon (ID 2) — Engineering Manager" in lines
    assert "- Kiri Lake (ID 3) — No Data" in lines
    assert "- Tavi (ID 4)" in lines
    assert [(r["ID"], r["Member"]) for r in _ranking_cells(output)] == [
        ("4", "Tavi"), ("1", "Sora Vale"),
    ]


def test_pipe_in_a_name_stays_inside_the_member_column(isolated_home) -> None:
    _seed(isolated_home, (21, "Sora\nVale | Dev", "Engineer", "active", 7))
    assert _capture_json(DASHBOARD)["member_rankings"][0]["member"] == "Sora\nVale | Dev"
    output = _capture(DASHBOARD)
    assert "- Sora Vale | Dev (ID 21)" in output.splitlines()
    row, = _ranking_cells(output)
    assert (row["ID"], row["Member"], float(row["Avg Activity"])) == ("21", r"Sora Vale \| Dev", 7)


@pytest.mark.parametrize("metrics", [
    {}, {"open_prs": 4}, {"issues_in_progress": None}, {"commits_count": None},
])
def test_merged_missing_scores_are_not_measured_zeros(isolated_home, metrics) -> None:
    _seed(
        isolated_home,
        (1, "Kiri", "Engineer", "active", None),
        (2, "Tavi", "Engineer", "active", 0),
    )
    _add_snapshot(isolated_home, 1, DAY, metrics, None)
    _add_snapshot(isolated_home, 1, DAY, metrics, None)
    _add_snapshot(isolated_home, 2, DAY, {}, None)

    data = _capture_json(DASHBOARD)
    assert [(r["member"], r["avg_score"]) for r in data["member_rankings"]] == [("Tavi", 0)]
    assert [(r["member"], r["has_data"], r["has_score"]) for r in data["eligible_members"]] == [
        ("Kiri", True, False), ("Tavi", True, True),
    ]
    output = _capture(DASHBOARD)
    assert "- Kiri (ID 1) — No Activity Score" in output.splitlines()
    assert [(r["Member"], float(r["Avg Activity"])) for r in _ranking_cells(output)] == [("Tavi", 0)]


@pytest.mark.parametrize("state", ["unavailable", "skipped"])
def test_missing_scores_distinguish_unavailable_and_observed_zeros(isolated_home, state) -> None:
    _seed(
        isolated_home,
        (1, "Ari", "Engineer", "active", None),
        (2, "Fera", "Engineer", "active", None),
    )
    for member_id, availability in [(1, state), (2, "observed")]:
        _add_snapshot(isolated_home, member_id, DAY, {
            "commits_count": 0, "source_availability": {"github": availability},
        }, None)
        _add_snapshot(isolated_home, member_id, DAY, {}, None)
    data = _capture_json(DASHBOARD)
    assert [(r["member"], r["avg_score"]) for r in data["member_rankings"]] == [("Fera", 0)]


def test_zero_ties_keep_first_snapshot_order(isolated_home) -> None:
    _seed(
        isolated_home,
        (1, "Ari", "Engineer", "active", None),
        (2, "Fera", "Engineer", "active", 0),
    )
    _add_snapshot(isolated_home, 1, DAY, {}, None)
    _add_snapshot(isolated_home, 1, NEXT_DAY, {}, None)
    _add_snapshot(isolated_home, 1, NEXT_DAY, {}, 0)
    assert [
        (r["member"], r["avg_score"], r["scored_days"], r["snapshots"])
        for r in _capture_json(DASHBOARD)["member_rankings"]
    ] == [("Ari", 0, 1, 2), ("Fera", 0, 1, 1)]


def test_ranking_discloses_the_number_of_days_in_the_average(isolated_home) -> None:
    _seed(
        isolated_home,
        (1, "Tavi", "Engineer", "active", 8),
        (2, "Rumi", "Engineer", "active", 12),
    )
    _add_snapshot(isolated_home, 1, NEXT_DAY, {"commits_count": 3}, None)
    _add_snapshot(isolated_home, 2, NEXT_DAY, {"commits_count": 0}, 0)
    data = _capture_json(DASHBOARD)
    assert data["total_commits"] == 23
    assert [
        (r["member"], r["avg_score"], r["scored_days"], r["snapshots"])
        for r in data["member_rankings"]
    ] == [("Tavi", 8, 1, 2), ("Rumi", 6, 2, 2)]
    assert [
        (r["Member"], float(r["Avg Activity"]), r["Scored Days"], r["Snapshots"])
        for r in _ranking_cells(_capture(DASHBOARD))
    ] == [("Tavi", 8, "1", "2"), ("Rumi", 6, "2", "2")]


def test_split_days_keep_measured_activity_and_count_once(isolated_home) -> None:
    _seed(
        isolated_home,
        (1, "Tavi", "Engineer", "active", None),
        (2, "Rumi", "Engineer", "active", None),
    )
    _add_snapshot(isolated_home, 1, DAY, {"commits_count": 80}, 80)
    _add_snapshot(isolated_home, 1, DAY, {"commits_count": 80}, 80)
    _add_snapshot(isolated_home, 1, NEXT_DAY, {}, 34)
    _add_snapshot(isolated_home, 2, DAY, {"reviews_given": 2}, None)
    _add_snapshot(isolated_home, 2, DAY, {"prs_opened": 1}, None)
    data = _capture_json(DASHBOARD)
    assert data["total_commits"] == 160
    assert [
        (r["member"], r["avg_score"], r["snapshots"]) for r in data["member_rankings"]
    ] == [("Tavi", 67, 2), ("Rumi", 7, 1)]


@pytest.mark.parametrize("missing_first", [True, False])
def test_missing_counters_never_erase_measured_activity(isolated_home, missing_first) -> None:
    _seed(isolated_home, (1, "Fera", "Engineer", "active", None))
    rows = [({"commits_count": None}, None), ({"commits_count": 3}, 3)]
    for metrics, score in (rows if missing_first else reversed(rows)):
        _add_snapshot(isolated_home, 1, DAY, metrics, score)
    data = _capture_json(DASHBOARD)
    assert data["total_commits"] == 3
    row, = data["member_rankings"]
    assert (row["avg_score"], row["scored_days"], row["snapshots"]) == (3, 1, 1)


@pytest.mark.parametrize("with_peer", [False, True], ids=["alone", "with-ranked-peer"])
def test_eligible_engineer_without_snapshots_has_no_score(isolated_home, with_peer) -> None:
    peers = [(2, "Tavi", "Engineer", "active", 8)] if with_peer else []
    _seed(isolated_home, (1, "Kiri", "Engineer", "active", None), *peers)
    data = _capture_json(DASHBOARD)
    output = _capture(DASHBOARD)
    for detail in _details(data, output, "Kiri"):
        assert re.search(r"\beligible\b", detail)
        assert not re.search(r"\b(score|activity) \d", detail)
        assert re.search(
            r"\b((no|without) (data|snapshots?)|has (data|snapshots?) (false|no)|"
            r"snapshots?( count)? 0|0 snapshots?)\b", detail,
        )
    if with_peer:
        assert [(r["member"], r["avg_score"]) for r in data["member_rankings"]] == [("Tavi", 8)]
    else:
        assert data["member_rankings"] == []
        assert not re.search(r'"(?:avg_)?score":\s*"?-?\d', json.dumps(data))
    assert all("Kiri" not in line for line in _rankings(output))


def test_organization_totals_include_excluded_activity(isolated_home) -> None:
    _seed(
        isolated_home,
        (1, "Tavi", "Engineer", "active", None),
        (2, "Sela", "Engineering Manager", "active", None),
        (3, "Zeri", "Engineer", "inactive", None),
    )
    _add_snapshot(isolated_home, 1, DAY, {"commits_count": 3, "prs_merged": 1}, 8)
    _add_snapshot(isolated_home, 2, DAY, {
        "commits_count": 10, "prs_merged": 9, "issues_completed": 7,
    }, 90)
    _add_snapshot(isolated_home, 3, DAY, {
        "commits_count": 5, "prs_merged": 6, "issues_completed": 8,
    }, 75)
    _add_snapshot(isolated_home, 2, "2026-06-15", {"commits_count": 4}, 4)
    _add_meeting(isolated_home, 2, DAY)
    _add_meeting(isolated_home, 3, NEXT_DAY)
    _add_meeting_item(isolated_home, 1, "action_item", "Review plan")
    _add_meeting_item(isolated_home, 2, "action_item", "Write notes", status="closed")

    data = _capture_json(DASHBOARD)
    assert data["active_members"] == 2
    assert data["total_commits"] == 18
    assert data["total_prs_merged"] == 16
    assert data["total_issues_completed"] == 15
    assert data["meetings"] == 2
    assert data["open_action_items"] == 1

    lines = _capture(DASHBOARD).splitlines()
    assert "**Active Members:** 2" in lines
    assert "**Total Commits:** 18" in lines
    assert "**Total PRs Merged:** 16" in lines
    assert "**Total Issues Completed:** 15" in lines
    assert "**Meetings:** 2" in lines
    assert "**Open Action Items:** 1" in lines

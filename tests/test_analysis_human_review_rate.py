"""Human approvals on an author's merges in the offline analysis report."""

import re
from pathlib import Path

import pytest

from ascend import clock
from ascend.commands import coach
from ascend.config import AscendConfig
from ascend.db import init_db
from ascend.integrations import github
from ascend.integrations.window_snapshot import blank_metrics
from ascend.snapshot_days import score_of
from tests.sync_watermark_support import DAY, START
from tests.test_reports import (
    _add_snapshot, _capture, _capture_json, isolated_home as isolated_home,
)

REPORT = ["report-analysis", "--days", "2"]
WITHOUT = "prs_merged_without_human_approval"


def _metrics(merged, without, reviews=0, *, state="observed"):
    metrics = blank_metrics({"github": state, "linear": "observed"})
    metrics.update(prs_merged=merged, reviews_given=reviews)
    if without is None:
        del metrics[WITHOUT]
    else:
        metrics[WITHOUT] = without
    return metrics


def _store(home, name, *days, title="Senior Engineer"):
    args = ["roster-add", name, "--title", title]
    if days[-1].get("source_availability", {}).get("github") != "skipped":
        args.extend(["--github", name.lower()])
    member = _capture_json(args)
    _capture(["roster-flag", name, "criticality:standard"])
    for offset, metrics in enumerate(reversed(days)):
        day = (START - offset * DAY).date().isoformat()
        _add_snapshot(home, member["id"], day, metrics, score_of(metrics))


@pytest.fixture
def workspace(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = AscendConfig(timezone="UTC", repos_dir=str(isolated_home / "repos"))
    monkeypatch.setattr(coach, "DB_PATH", isolated_home / "ascend.db")
    monkeypatch.setattr(coach, "load_config", lambda: config)
    monkeypatch.setattr(clock, "now", lambda: START)
    monkeypatch.setattr(github, "first_commit_date", lambda *a, **kw: "2025-12-05")
    monkeypatch.setattr(github, "tenure_weeks", lambda first: 52.0)
    init_db(coach.DB_PATH).close()
    # A measured example in a different cohort identifies the new columns even
    # when the engineer under test has a zero or unavailable rate.
    _store(isolated_home, "Tavi", _metrics(4, 1, 9), title="Staff Engineer")
    return isolated_home


def _profiles():
    return {p["member"]: p for p in _capture_json(REPORT)["engineers"]}


def _field(profiles, *values):
    # The standard names the input counters but leaves the derived keys open.
    metrics = profiles["Tavi"]["metrics"]
    matches = [
        key for key, value in metrics.items()
        if key != "reviews_given" and re.search(r"approv|review", key, re.I) and value in values
    ]
    assert len(matches) == 1, f"Expected one approval metric for {values} in {metrics}"
    return matches[0]


def _unavailable(profiles, name):
    key = _field(profiles, 0.75, 75)
    profile = profiles[name]
    assert profile["metrics"][key] is None
    assert profile.get("standing", {}).get(key) is None


def _messages(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        children = value.values() if isinstance(value, dict) else value
        for child in children:
            yield from _messages(child)


def _explanation(profile):
    # Ignore field names, DORA's own denominator and the generic catchable-errors gap.
    details = {key: value for key, value in profile.items() if key != "frameworks"}
    text = _capture(REPORT + ["--member", profile["member"]])
    lines = [line for line in text.splitlines() if "catchable-errors" not in line]
    return "\n".join([*_messages(details), *lines]).replace("_", " ").casefold()


def test_approvals_are_separate_from_reviews_given(workspace: Path) -> None:
    _store(workspace, "Neri", _metrics(5, 3, 9))
    profiles = _profiles()
    metrics = profiles["Tavi"]["metrics"]
    other = profiles["Neri"]["metrics"]
    assert metrics["prs_merged"] == 4
    assert metrics[WITHOUT] == 1
    approved = _field(profiles, 3)
    rate = _field(profiles, 0.75, 75)
    assert (metrics[approved], other[approved]) == (3, 2)
    assert (metrics[rate], other[rate]) in ((0.75, 0.4), (75, 40))
    assert metrics["reviews_given"] == other["reviews_given"] == 9


def test_period_uses_summed_counts(workspace: Path) -> None:
    # The older row with missing evidence falls outside the two-day report.
    _store(workspace, "Neri", _metrics(5, None), _metrics(1, 1), _metrics(9, 0))
    profiles = _profiles()
    metrics = profiles["Neri"]["metrics"]
    assert metrics["prs_merged"] == 10
    assert metrics[WITHOUT] == 1
    assert metrics[_field(profiles, 3)] == 9
    key = _field(profiles, 0.75, 75)
    expected = 0.9 if profiles["Tavi"]["metrics"][key] == 0.75 else 90
    assert metrics[key] == pytest.approx(expected)


def test_no_approved_merges_is_measured_zero(workspace: Path) -> None:
    _store(workspace, "Neri", _metrics(3, 3))
    profiles = _profiles()
    metrics = profiles["Neri"]["metrics"]
    assert metrics[_field(profiles, 3)] == 0
    rate = metrics[_field(profiles, 0.75, 75)]
    assert type(rate) in (int, float)
    assert rate == 0


def test_no_merges_explains_missing_denominator(workspace: Path) -> None:
    _store(workspace, "Neri", _metrics(0, 0, 9))
    profiles = _profiles()
    assert profiles["Neri"]["metrics"]["prs_merged"] == 0
    _unavailable(profiles, "Neri")
    assert re.search(
        r"denominator|\b(?:no|zero|0) (?:merg|prs?\b|pull request)|merges? (?:is |are )?zero",
        _explanation(profiles["Neri"]),
    )


def test_historical_merges_without_counter_are_an_evidence_gap(workspace: Path) -> None:
    _store(workspace, "Neri", _metrics(5, None))
    profiles = _profiles()
    profile = profiles["Neri"]
    assert profile["metrics"]["prs_merged"] == 5
    _unavailable(profiles, "Neri")
    assert profile["metrics"].get(WITHOUT) is None
    assert profile["metrics"].get(_field(profiles, 3)) is None
    assert re.search(
        r"missing|incomplete|unavailable|unknown|absent|unobserved|(?:data|evidence) gap"
        r"|not (?:recorded|observed|collected|available)|no (?:approval )?evidence",
        _explanation(profile),
    )


def test_complete_day_cannot_fill_a_missing_counter(workspace: Path) -> None:
    _store(workspace, "Neri", _metrics(5, None), _metrics(4, 0))
    _unavailable(_profiles(), "Neri")


def test_unobserved_github_counts_are_not_evidence(workspace: Path) -> None:
    _store(workspace, "Neri", _metrics(4, 1, state="unknown"))
    _unavailable(_profiles(), "Neri")


def test_legacy_counts_without_a_source_marker_are_not_evidence(workspace: Path) -> None:
    legacy = _metrics(4, 0)
    del legacy["source_availability"]
    _store(workspace, "Neri", legacy)
    _unavailable(_profiles(), "Neri")


@pytest.mark.parametrize("state", ["skipped", "unavailable"])
def test_placeholder_day_does_not_complete_a_period(workspace: Path, state: str) -> None:
    _store(workspace, "Neri", _metrics(0, 0, state=state), _metrics(4, 0))
    _unavailable(_profiles(), "Neri")


def test_skipped_github_zeros_are_unavailable_in_json(workspace: Path) -> None:
    _store(workspace, "Neri", _metrics(0, 0, state="skipped"))
    _unavailable(_profiles(), "Neri")


def test_skipped_github_zeros_are_unavailable_in_text(workspace: Path) -> None:
    _store(workspace, "Neri", _metrics(0, 0, state="skipped"))
    text = _capture(REPORT)
    summary, heading, review = text.partition("Human review rate")
    assert heading, text
    lines = summary.splitlines()
    header = next(line.split() for line in lines if line.startswith("Engineer"))
    tavi = next(line.split() for line in lines if line.startswith("Tavi"))
    assert tavi[header.index("Rev")] == "9", text

    rows = {}
    for line in review.splitlines():
        if line.startswith("|"):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            rows[cells[0]] = cells
    column = rows["Engineer"].index("Rate")
    measured = rows["Tavi"][column]
    skipped = " ".join(rows["Neri"])
    rate = r"(?<![\d.])(?:75(?:\.0+)?|0\.750*)(?![\d.])"
    assert re.search(rate, measured), text
    missing = r"\b(?:unknown|unavailable|skipped|n/?a)\b|(?<!\S)[?—–-](?!\S)"
    assert re.search(missing, skipped, re.I), text
    assert not re.search(r"\d\s*%", skipped), text
    # A dash in a count column must not hide a numeric zero under a % heading.
    assert re.search(missing, rows["Neri"][column], re.I), text


@pytest.mark.parametrize("counts", [
    [(4, 4), (4, 2), (4, 0)],
    [(2, 2), (10, 5), (1, 0)],  # Same rates, different approved counts.
])
def test_only_measured_peer_rates_enter_standing(workspace: Path, counts: list) -> None:
    names = ("Neri", "Luma", "Sori")
    for name, (merged, without) in zip(names, counts):
        _store(workspace, name, _metrics(merged, without))
    _store(workspace, "Mavi", _metrics(0, 0))
    _store(workspace, "Vela", _metrics(5, None))
    _store(workspace, "Sela", _metrics(4, 0, state="unknown"))
    profiles = _profiles()
    key = _field(profiles, 0.75, 75)
    rates = [profiles[name]["metrics"][key] for name in names]
    assert rates == ([0, 0.5, 1] if profiles["Tavi"]["metrics"][key] == 0.75 else [0, 50, 100])
    assert [profiles[name]["standing"][key] for name in names] == [-1.22, 0, 1.22]
    for name in ("Mavi", "Vela", "Sela"):
        _unavailable(profiles, name)


def test_approvals_do_not_change_the_activity_score(workspace: Path) -> None:
    assert score_of(_metrics(4, 0, 9)) == score_of(_metrics(4, 4, 9)) == 38
    _store(workspace, "Neri", _metrics(4, 4, 9))
    profiles = _profiles()
    for name in ("Tavi", "Neri"):
        space = profiles[name]["frameworks"]["space"]
        assert space["Activity"]["value"] == 0
        assert space["Communication"]["value"] == 9

"""Check the worked examples in ANALYSIS_STANDARD.md against offline GitHub events."""

import re
from pathlib import Path

import pytest

from ascend.integrations.github_metrics import slice_metrics
from ascend.integrations.github_window import GithubRead, _rework_events, _take_pulls
from ascend.sync_windows import Window

from .sync_watermark_support import DAY, HOUR, START

SLICE = Window(since=START, until=START + 4 * HOUR)


@pytest.fixture(scope="module")
def guide() -> str:
    path = Path(__file__).resolve().parents[1] / "ANALYSIS_STANDARD.md"
    text = path.read_text(encoding="utf-8").replace("\\_", "_")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    lines = re.sub(r'[`*"]', "", text).casefold().splitlines()

    # A field can label a column instead of appearing beside each value.
    headers = []
    for i, line in enumerate(lines):
        if "|" not in line:
            headers = []
        elif i and re.fullmatch(r"[ |:-]+", line):
            headers = lines[i - 1].strip().strip("|").split("|")
        elif headers:
            cells = line.strip().strip("|").split("|")
            for j, header in enumerate(headers[:len(cells)]):
                if re.fullmatch(r"\w+_\w+", header.strip()):
                    cells[j] = f"{header.strip()} = {cells[j].strip()}"
            lines[i] = "| " + " | ".join(cells) + " |"
    return "\n".join(lines)


def _context(guide: str, field: str) -> str:
    """Include adjacent paragraphs so the explanation and example can be separate."""
    paragraphs = re.split(r"\n\s*\n", guide)
    nearby = []
    for i, paragraph in enumerate(paragraphs):
        if re.search(rf"\b{field}\b", paragraph):
            nearby.extend(paragraphs[max(0, i - 1):i + 2])
    assert nearby, f"ANALYSIS_STANDARD.md does not identify {field}"
    return "\n\n".join(nearby)


def _published(text: str, field: str) -> float:
    """Read a labelled value in prose, a code example or a Markdown table."""
    label = rf"\b{field}\b(?:\s+for\s+\w+)?"
    number = r"(\d+(?:\.\d+)?|\.\d+|one|two|eight)\b(?!\.\d)(\s*%)?(?!\s*/\s*\d)"
    link = r"[\s:|=→>≈–—+]*(?:(?:is|of|as|equals?)\s+)?"
    # Allow the arithmetic before a result, e.g. test_ratio = 2 / (8 + 2) = 0.2.
    calculation = r"(?:[\d.()+/÷\s]+[=≈→]\s*)?"
    match = re.search(rf"{label}{link}{calculation}{number}", text)
    if not match:
        match = re.search(rf"(?<![\w.]){number}\s+{label}", text)
    assert match, f"No worked value for {field}"
    value, percent = match.groups()
    assert not percent or field == "test_ratio", f"{field} is a count"
    words = {"one": "1", "two": "2", "eight": "8"}
    return float(words.get(value, value)) / (100 if percent else 1)


@pytest.mark.parametrize(
    ("field", "expected"),
    [("prod_lines_added", 8), ("test_lines_added", 2), ("test_ratio", 0.2)],
)
def test_classified_lines(guide: str, field: str, expected: float) -> None:
    files = [("src/kite.py", 8, 0), ("tests/test_kite.py", 2, 0)]
    read = GithubRead(
        window=SLICE, handles=["Neri"],
        commits=[{"handle": "Neri", "at": START, "files": files}],
    )
    metrics = slice_metrics(read, SLICE)["Neri"]
    assert metrics[field] == expected
    example = _context(guide, field)
    for path, _, _ in files:
        assert path in example
    assert _published(example, field) == metrics[field]


def test_line_counts_are_not_listed_as_uncollected(guide: str) -> None:
    # Correct examples elsewhere cannot fix a contradictory list or table entry.
    # Other signals and derived rates can still have collection gaps.
    counts = r"\b(?:classified\s+line\s+counts?|prod_lines_added|test_lines_added)\b"
    gap = r"\b(?:uncollected|not\s+(?:yet\s+)?collected)\b"
    assert not re.search(rf"{gap}[\s:|#-]*(?:\d+[.)]\s*)?{counts}", guide)
    assert not re.search(rf"{counts}[\s:|–—-]*(?:are\s+)?{gap}", guide)


@pytest.fixture
def rework_metrics() -> dict:
    touches = {("blue", "wing.py"): [
        (int((START - 2 * DAY).timestamp()), "Neri", False),
        (int(START.timestamp()), "Luma", True),
    ]}
    read = GithubRead(window=SLICE, handles=["Neri", "Luma"], rework=_rework_events(touches))
    return slice_metrics(read, SLICE)


@pytest.mark.parametrize(
    ("member", "field"),
    [("Neri", "fixed_by_others"), ("Luma", "fixes_others")],
)
def test_rework_direction(guide: str, rework_metrics: dict, member: str, field: str) -> None:
    metrics = rework_metrics[member]
    assert metrics[field] == 1

    # Both counts are one. A correct number beside the wrong person is still wrong.
    example = _context(guide, field)
    assert re.search(
        r"\b(?:2|two)[\s-]*(?:days?|d)\b|\b48[\s-]*(?:hours?|h)\b"
        r"|\bday\s+(?:1|one)\b.*?\bday\s+(?:3|three)\b", example, re.DOTALL,
    )
    assert _repair_count(example, member, field) == metrics[field]


def _repair_count(example: str, member: str, field: str) -> float:
    # Use the member's row whether the field labels a cell or a whole column.
    credit = [
        _published(row, field) for row in example.splitlines()
        if re.match(rf"\s*\|?\s*{member}\s*\|", row, re.I) and field in row
    ]
    # Inline pairs can share an increment, or put the field before the member.
    names = r"(neri|luma)"
    fields = r"(fixed_by_others|fixes_others)"
    text = re.sub(rf"\b{fields}\s+for\s+{names}\b", r"\2 \1", example)
    text = re.sub(rf"\b(\d+|one|two|eight)\s+{fields}\b", r"\2 = \1", text)
    pair = rf"\b{names}\b(?:['’]s)?[\s:]*(?:gets\s+)?{fields}\b"
    link = r"(?:[+:=→>≈–—]+|is|of|as|equals?|(?:\w+\s+){0,2}by\b)"
    entries = rf"{pair}(?:\s+and\s+{pair})?\s*{link}\s*(\S+(?:\s*[%/]\s*\d*)?)"
    for name, counter, other, second, value in re.findall(entries, text):
        if (member.casefold(), field) in ((name, counter), (other, second)):
            credit.append(_published(f"{field} = {value}", field))
    assert credit, f"Missing {field} for {member}"
    assert len(set(credit)) == 1, f"Conflicting values for {member}'s {field}"
    return credit[0]


@pytest.mark.parametrize("example", [
    "neri gets fixed_by_others = 1 and luma gets fixes_others = 1.",
    "this increments neri's fixed_by_others and luma's fixes_others by one.",
    "this increments fixed_by_others for neri and fixes_others for luma by one.",
    "neri gets one fixed_by_others and luma gets one fixes_others.",
    "neri: fixed_by_others +1, luma: fixes_others += 1.",
    "neri’s fixed_by_others is one. luma’s fixes_others equals 1.",
    "luma’s fixes_others and neri’s fixed_by_others each increase by one.",
])
def test_rework_increments_both_counters(guide: str, rework_metrics: dict, example: str) -> None:
    # The published example and each alternative must independently match the same repair.
    neri = rework_metrics["Neri"]["fixed_by_others"]
    luma = rework_metrics["Luma"]["fixes_others"]
    for text in (example, _context(guide, "fixed_by_others")):
        assert _repair_count(text, "Neri", "fixed_by_others") == 1 == neri
    for text in (example, _context(guide, "fixes_others")):
        assert _repair_count(text, "Luma", "fixes_others") == 1 == luma
    with pytest.raises(AssertionError):
        _repair_count(example, "Luma", "fixed_by_others")


def test_rework_values_are_counts_for_the_named_field(guide: str, rework_metrics: dict) -> None:
    metrics = rework_metrics["Luma"]
    row = "| luma | fixed_by_others = 0 | fixes_others = 1 |"
    assert _repair_count(row, "Luma", "fixed_by_others") == 0 == metrics["fixed_by_others"]
    for text in (row, _context(guide, "fixes_others")):
        assert _repair_count(text, "Luma", "fixes_others") == 1 == metrics["fixes_others"]
    neri = rework_metrics["Neri"]["fixed_by_others"]
    example = _context(guide, "fixed_by_others")
    assert _repair_count(example, "Neri", "fixed_by_others") == 1 == neri
    with pytest.raises(AssertionError):
        _repair_count("neri: fixed_by_others = 1 / 2", "Neri", "fixed_by_others")


def test_rework_rate_follows_distinct_original_commits(guide: str) -> None:
    # Two files came from one original commit exactly 14 days before the repair.
    original = int((START - 14 * DAY).timestamp())
    repair = (int(START.timestamp()), "Luma", True)
    touches = {
        ("blue", path): [(original, "Neri", False), repair] for path in ("wing.py", "tail.py")
    }
    # A third file last touched one second earlier falls outside the window.
    touches["blue", "old.py"] = [(original - 1, "Neri", False), repair]
    read = GithubRead(window=SLICE, handles=["Neri", "Luma"], rework=_rework_events(touches))
    assert slice_metrics(read, SLICE)["Neri"]["fixed_by_others"] == 2
    context = _context(guide, "fixed_by_others")
    assert re.search(r"\b(?:distinct|unique|once|deduplicat\w*)\b", context)
    assert any(
        re.search(r"\b(?:counts?|totals?|counters?)\b", phrase)
        and re.search(r"\b(?:cannot|insufficient|need\w*|require\w*)\b|n['’]t", phrase)
        for phrase in context.split(".")
    )
    assert re.search(
        r"\b(?:follow\w*|forward|after|next|subsequent)\b[^.]*\b14[\s-]+days?\b"
        r"|\b14[\s-]+days?\b[^.]*\b(?:after|follow\w*|ahead)\b", context,
    )


@pytest.fixture
def tavi_metrics() -> dict:
    read = GithubRead(window=SLICE, handles=["Tavi"])
    for approvals in (0, 1):
        read.merged.append({
            "pr": {"author": "Tavi", "human_approvals": approvals},
            "at": START + approvals * HOUR, "created": START - HOUR,
        })
    return slice_metrics(read, SLICE)["Tavi"]


def test_merges_without_human_approval(guide: str, tavi_metrics: dict) -> None:
    metrics = tavi_metrics
    field = "prs_merged_without_human_approval"
    assert metrics["prs_merged"] == 2
    assert metrics[field] == 1
    example = _context(guide, field)
    assert re.search(r"\btavi\b", example)
    assert _published(example, field) == metrics[field]


def test_approval_rate_needs_a_denominator(guide: str, tavi_metrics: dict) -> None:
    context = _context(guide, "prs_merged_without_human_approval")
    _check_approval_rate(context, tavi_metrics)


@pytest.mark.parametrize("counts", [
    "", "prs_merged = 2.", "prs_merged_without_human_approval = 1.",
])
def test_approval_formula_needs_published_counts(
    guide: str, tavi_metrics: dict, counts: str,
) -> None:
    field = "prs_merged_without_human_approval"
    _check_approval_rate(_context(guide, field), tavi_metrics)
    with pytest.raises(AssertionError):
        _check_approval_rate(f"rate. {counts} {field} / prs_merged", tavi_metrics)


def _check_approval_rate(context: str, metrics: dict) -> None:
    assert re.search(r"\b(?:rates?|share|fraction|percent\w*|proportion|ratio)\b|%", context)
    assert re.search(
        r"\b(?:prs_merged|denominator)\b|1\s*[/÷]\s*2|(?:all|total|over|by)\s+merg",
        context,
    )
    field = "prs_merged_without_human_approval"
    text = re.sub(r"\bsum\s*\(\s*(\w+)\s*\)", r"\1", context)
    ratio = re.compile(rf"\b{field}\s*(?:[/÷]|over|(?:divided\s+)?by)\s*prs_merged\b")
    formula = ratio.search(text)
    assert formula, "Use all merged PRs as the denominator for zero observed approvals"

    # Keep the worked percentage attached to the rate when counts precede their labels.
    counts = ratio.sub("rate", text)
    merged = metrics["prs_merged"]
    assert _published(counts, "prs_merged") == merged == 2
    unapproved = _published(counts, field)
    assert unapproved == metrics[field] == 1
    fraction = re.match(
        r"\s*[(=]?\s*([+-]?\d+)\s*[/÷]\s*([+-]?\d+)(?:\s*=\s*([+-]?\d+(?:\.\d+)?)\s*%)?",
        text[formula.end():],
    )
    if fraction:
        count, total, percent = fraction.groups()
        assert (int(count), int(total)) == (unapproved, merged)
        if percent is not None:
            assert float(percent) == 100 * int(count) / merged


@pytest.mark.parametrize(("total", "formula"), [
    (7, ""), (2, ""), (7, "prs_merged_without_human_approval / prs_merged"),
    (2, "prs_merged_without_human_approval / reviews_given"),
    (2, "prs_merged_without_human_approval / prs_merged (1/7)"),
    (2, "prs_merged_without_human_approval / prs_merged (1/2 = -50%)"),
])
def test_incorrect_approval_denominator(
    guide: str, tavi_metrics: dict, total: int, formula: str,
) -> None:
    # The guide must be correct before we check that the malformed variant fails.
    _check_approval_rate(_context(guide, "prs_merged_without_human_approval"), tavi_metrics)
    example = f"review rate. tavi: prs_merged = {total}, prs_merged_without_human_approval = 1."
    with pytest.raises(AssertionError):
        _check_approval_rate(f"{example} {formula}", tavi_metrics)


@pytest.mark.parametrize("counts", [
    "prs_merged = two, prs_merged_without_human_approval = one",
    "two prs_merged, one prs_merged_without_human_approval",
])
def test_observed_rate_can_use_sums(guide: str, tavi_metrics: dict, counts: str) -> None:
    example = (
        f"rate: {counts}. "
        "sum(prs_merged_without_human_approval) / sum(prs_merged) (1 / 2 = 50%)"
    )
    for text in (example, _context(guide, "prs_merged_without_human_approval")):
        _check_approval_rate(text, tavi_metrics)


def test_approval_observation_time(guide: str) -> None:
    read = GithubRead(window=SLICE, handles=["Tavi"])
    pr = {
        "author": {"login": "Tavi"}, "mergedAt": START.isoformat(),
        "latestReviews": [{
            "author": {"login": "Vela"}, "state": "APPROVED",
            "submittedAt": (START + HOUR).isoformat(),
        }],
    }
    _take_pulls(read, [pr], [], "blue", {"Tavi"})
    assert read.merged[0]["pr"]["human_approvals"] == 1
    assert slice_metrics(read, SLICE)["Tavi"]["prs_merged_without_human_approval"] == 0
    context = _context(guide, "prs_merged_without_human_approval")
    assert any(
        "latestreviews" in phrase
        and re.search(r"\b(?:collection|collected|fetched|retrieved|read[- ]time)\b", phrase)
        for phrase in context.split(".")
    )
    assert re.search(r"\b(?:mergedat|at\s+merge|merge[- ]time)\b", context)


def test_cross_repo_reviews(guide: str) -> None:
    read = GithubRead(window=SLICE, handles=["Vela"])
    for i, repo in enumerate(("amber", "blue", "blue")):
        read.reviews.append({"reviewer": "Vela", "repo": repo, "at": START + i * HOUR})
    metrics = slice_metrics(read, SLICE)["Vela"]
    field = "reviews_cross_repo"
    assert metrics["reviews_given"] == 3
    assert metrics[field] == 1
    example = _context(guide, field)
    for name in ("vela", "blue", "amber"):
        assert re.search(rf"\b{name}\b", example)
    assert _published(example, field) == metrics[field]


def test_home_is_estimated_from_review_frequency(guide: str) -> None:
    context = _context(guide, "reviews_cross_repo")
    assert re.search(r"\b(?:home|primary|main)\b", context)
    frequency = r"\b(?:most|highest|largest|greatest|top|plurality|mode|busiest|maximum|argmax)\b"
    assert any(
        re.search(frequency, phrase) and re.search(r"\b(?:review\w*|frequent\w*|busiest)\b", phrase)
        for phrase in re.split(r"[.;]", context)
    )


@pytest.mark.parametrize(("field", "expected"), [("files_touched", 2), ("foundation_files", 1)])
def test_foundation_files(guide: str, field: str, expected: int) -> None:
    read = GithubRead(
        window=SLICE, handles=["Sori", "Mavi"],
        touches=[
            {"repo": "blue", "path": "wing.py", "at": START, "handle": "Sori"},
            {"repo": "blue", "path": "tail.py", "at": START, "handle": "Sori"},
            {"repo": "blue", "path": "wing.py", "at": START + HOUR, "handle": "Mavi"},
        ],
    )
    metrics = slice_metrics(read, SLICE)["Sori"]
    assert metrics[field] == expected
    example = _context(guide, field)
    assert re.search(r"\bsori\b", example) and re.search(r"\bmavi\b", example)
    # A table may also show Mavi's own counts.
    rows = re.split(r"\n(?=\s*\|)|;|\.\s+", example)
    first = [row for row in rows if not re.search(r"\bmavi\s*[:.|]", row)]
    assert _published(" ".join(first), field) == metrics[field]


@pytest.mark.parametrize(("later", "expected"), [(None, 0), ("Sori", 0), ("Mavi", 1)])
def test_foundation_needs_two_roster_members(guide: str, later: str | None, expected: int) -> None:
    read = GithubRead(
        window=SLICE, handles=["Sori", "Mavi"],
        touches=[
            {"repo": "blue", "path": "wing.py", "at": START, "handle": "Sori"},
            {"repo": "blue", "path": "wing.py", "at": START + HOUR, "handle": later},
        ],
    )
    metrics = slice_metrics(read, SLICE)["Sori"]
    assert metrics["files_touched"] == 1
    assert metrics["foundation_files"] == expected
    context = _context(guide, "foundation_files")
    assert re.search(r"\b(?:different|distinct|another|second|two)\b[^.]*\broster\b", context)


def test_first_touch_is_not_proof_of_creation(guide: str) -> None:
    context = _context(guide, "foundation_files")
    assert re.search(r"\b(?:first|earliest|initial)\b", context)
    creation = r"\b(?:creat\w*|origin\w*|authorship|new files?|predate\w*)\b"
    caveat = (
        r"\b(?:not|no|never|cannot|proxy|estimate|approximation|unknown|unproven|may)\b|n['’]t"
    )
    assert any(
        re.search(creation, phrase) and re.search(caveat, phrase)
        for phrase in re.split(r"[.;]|\bbut\b", context)
    )


def test_coverage_addresses_storage_and_primary_reporting(guide: str) -> None:
    # The introduction already names the command. Look for its coverage alongside
    # the stored evidence, without prescribing which fields the report must omit.
    sections = re.split(r"(?m)^##\s+", guide)
    assert any(
        re.search(r"\b(?:report[- ]analysis|primary report)\b", section)
        and re.search(r"\b(?:snapshots?|stor\w*|record\w*|emit\w*|computed)\b", section)
        for section in sections
    )

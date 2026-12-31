"""Check the worked examples in ANALYSIS_STANDARD.md against offline GitHub events."""

import re
from pathlib import Path

import pytest

from ascend.integrations.github_metrics import slice_metrics
from ascend.integrations.github_window import GithubRead, _rework_events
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


@pytest.mark.parametrize(
    ("member", "field"),
    [("Neri", "fixed_by_others"), ("Luma", "fixes_others")],
)
def test_rework_direction(guide: str, member: str, field: str) -> None:
    touches = {("blue", "wing.py"): [
        (int((START - 2 * DAY).timestamp()), "Neri", False),
        (int(START.timestamp()), "Luma", True),
    ]}
    read = GithubRead(window=SLICE, handles=["Neri", "Luma"], rework=_rework_events(touches))
    metrics = slice_metrics(read, SLICE)[member]
    assert metrics[field] == 1

    # Both counts are one. A correct number beside the wrong person is still wrong.
    example = _context(guide, field)
    assert re.search(
        r"\b(?:2|two)[\s-]*(?:days?|d)\b|\b48[\s-]*(?:hours?|h)\b"
        r"|\bday\s+(?:1|one)\b.*?\bday\s+(?:3|three)\b", example, re.DOTALL,
    )
    clauses = re.split(
        r"[,;/]|\.\s+|\b(?:and|while|whereas)\b|\n(?=\s*(?:[-|]|(?:neri|luma)[:.]))",
        example,
    )
    credit = [part for part in clauses if re.search(rf"\b{member}\b", part, re.I) and field in part]
    assert credit, f"Missing {field} for {member}"
    assert _published(" ".join(credit), field) == metrics[field]


def test_merges_without_human_approval(guide: str) -> None:
    read = GithubRead(window=SLICE, handles=["Tavi"])
    for approvals in (0, 1):
        read.merged.append({
            "pr": {"author": "Tavi", "human_approvals": approvals},
            "at": START + approvals * HOUR, "created": START - HOUR,
        })
    metrics = slice_metrics(read, SLICE)["Tavi"]
    field = "prs_merged_without_human_approval"
    assert metrics["prs_merged"] == 2
    assert metrics[field] == 1
    example = _context(guide, field)
    assert re.search(r"\btavi\b", example)
    assert _published(example, field) == metrics[field]


def test_approval_rate_needs_a_denominator(guide: str) -> None:
    context = _context(guide, "prs_merged_without_human_approval")
    assert re.search(r"\b(?:rates?|share|fraction|percent\w*|proportion|ratio)\b|%", context)
    assert re.search(
        r"\b(?:prs_merged|denominator)\b|1\s*[/÷]\s*2|(?:all|total|over|by)\s+merg",
        context,
    )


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

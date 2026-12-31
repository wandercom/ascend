"""Git's quoted numstat paths must be decoded before counting authored lines."""

from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.integrations import git_history
from ascend.integrations.github_metrics import slice_metrics
from ascend.integrations.github_window import GithubRead
from ascend.sync_windows import Window

from .sync_watermark_support import HOUR, START

WINDOW = Window(since=START, until=START + HOUR)


def read_commit(*rows: tuple[str, str, str], body: str = "") -> dict:
    """Supply one LOG_FORMAT record with the path fields exactly as Git prints them."""
    stats = "\n".join("\t".join(row) for row in rows)
    stdout = "\x00".join([
        "", "a" * 40, "Nemi", "nemi@example.invalid", "Update leaves",
        START.isoformat(), str(int(START.timestamp())), body, f"\n\n{stats}\n",
    ])
    with (
        patch.object(git_history.git_prefetch, "prefetch"),
        patch.object(git_history, "_run", return_value=(stdout, "", 0)) as command,
    ):
        history = git_history.read_history(Path("sample"), WINDOW.since.isoformat(), limit=5)
    command.assert_called_once()
    assert history.status == "complete", history.reason
    record, = history.records
    return record


def metrics(record: dict) -> dict:
    read = GithubRead(
        window=WINDOW, handles=["nemi"],
        commits=[{"handle": "nemi", "at": START, "files": record["files"]}],
    )
    return slice_metrics(read, WINDOW)["nemi"]


def test_octal_utf8_source_counts_additions_and_deletions() -> None:
    record = read_commit(("8", "2", r'"src/caf\303\251.py"'))

    totals = metrics(record)
    assert totals["prod_lines_added"] == 8
    assert totals["prod_lines_deleted"] == 2
    assert record["files"] == [("src/café.py", 8, 2)]


def test_quoted_test_path_contributes_to_test_ratio() -> None:
    record = read_commit(
        ("6", "0", "src/leaf.py"),
        ("2", "0", r'"tests/test_\303\251t\303\251.py"'),
    )

    totals = metrics(record)
    assert totals["prod_lines_added"] == 6
    assert totals["test_lines_added"] == 2
    assert totals["test_ratio"] == 0.25
    assert record["files"] == [("src/leaf.py", 6, 0), ("tests/test_été.py", 2, 0)]


def test_quoted_generated_path_adds_no_authored_lines() -> None:
    record = read_commit(("40", "0", r'"generated/\303\251cho.py"'))

    totals = metrics(record)
    assert totals["generated_lines_added"] == 40
    assert totals["prod_lines_added"] == 0
    assert totals["test_lines_added"] == 0
    assert record["files"] == [("generated/écho.py", 40, 0)]


@pytest.mark.parametrize(
    ("quoted", "path"),
    [
        (r'"src/a\"b.py"', 'src/a"b.py'),
        # With core.quotePath=false, Git still quotes the double quote.
        (r'"src/maïs\"vert.py"', 'src/maïs"vert.py'),
    ],
)
def test_escaped_double_quote_in_source_path(quoted: str, path: str) -> None:
    record = read_commit(("3", "0", quoted))

    assert record["files"] == [(path, 3, 0)]
    assert metrics(record)["prod_lines_added"] == 3


def test_tab_and_literal_backslash_t_are_distinct_source_paths() -> None:
    record = read_commit(
        ("4", "0", r'"src/a\tb.py"'),
        ("7", "0", r'"src/a\\tb.py"'),
    )

    assert record["files"] == [("src/a\tb.py", 4, 0), (r"src/a\tb.py", 7, 0)]
    assert metrics(record)["prod_lines_added"] == 11


def test_unquoted_path_keeps_literal_characters() -> None:
    path = "src/l'été en vert.py "  # The trailing space is part of the filename.
    record = read_commit(("1", "0", path))

    assert record["files"] == [(path, 1, 0)]


def test_quoted_numstat_in_body_stays_in_the_message() -> None:
    body = 'Example\n\n50\t0\t"src/caf\\303\\251.py"\n'
    record = read_commit(("1", "0", "src/leaf.py"), body=body)

    assert record["body"] == body
    assert record["files"] == [("src/leaf.py", 1, 0)]


def test_quoted_binary_path_keeps_zero_line_counts() -> None:
    record = read_commit(("-", "-", r'"assets/plot\nblue.png"'))

    assert record["files"] == [("assets/plot\nblue.png", 0, 0)]

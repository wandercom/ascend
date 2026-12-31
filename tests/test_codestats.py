"""File classification and line totals for the authored-code ratio."""

import pytest

from ascend.integrations import codestats


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("assets/icon.png", "generated"),
        ("tests/generated/client.py", "generated"),
        ("tests/fixtures/example.py", "fixture"),
        ("data/parser.py", "prod_code"),
        ("tests/example.py", "test"),
        ("settings.toml", "config"),
    ],
)
def test_classify(path: str, expected: str) -> None:
    assert codestats.classify(path) == expected


def test_empty_line_stats() -> None:
    assert codestats.empty_line_stats() == {
        "prod_added": 0,
        "prod_deleted": 0,
        "test_added": 0,
        "generated_added": 0,
        "data_added": 0,
        "other_added": 0,
    }


def test_production_rows_accumulate() -> None:
    stats = codestats.empty_line_stats()
    codestats.accumulate(stats, "src/parser.py", 8, 3)
    codestats.accumulate(stats, "src/reader.py", 5, 1)

    assert stats["prod_added"] == 13
    assert stats["prod_deleted"] == 4


def test_mixed_rows_keep_separate_totals() -> None:
    stats = codestats.empty_line_stats()
    codestats.accumulate(stats, "tests/test_parser.py", 7, 1)
    codestats.accumulate(stats, "tests/test_reader.py", 2, 0)
    codestats.accumulate(stats, "tests/fixtures/input.json", 12, 3)
    codestats.accumulate(stats, "docs/usage.md", 6, 2)

    assert stats["test_added"] == 9
    assert stats["generated_added"] == 12
    assert stats["other_added"] == 6


def test_ratio_without_rows() -> None:
    assert codestats.test_ratio(codestats.empty_line_stats()) == 0.0


def test_ratio_with_only_non_authored_additions() -> None:
    stats = codestats.empty_line_stats()
    codestats.accumulate(stats, "generated/client.py", 15, 0)
    codestats.accumulate(stats, "data/records.csv", 10, 0)
    codestats.accumulate(stats, "docs/usage.md", 5, 0)

    assert codestats.test_ratio(stats) == 0.0

"""Composite vs. measured volume (ANALYSIS_STANDARD.md §1.5, Gate 2)."""

from __future__ import annotations

import inspect
import re
from dataclasses import asdict, is_dataclass
from importlib import import_module

import pytest

NO_VARIATION = (
    r"constant|identical|equal|same|(?:no|zero|lack of|without) .*"
    r"(?:variance|variation|variability|spread|standard deviation)"
    r"|(?:must|not|doesn't) vary|(?:variance|spread|standard deviation) (?:is )?(?:zero|0)"
)
INSUFFICIENT_DATA = (
    r"(?:insufficient|too few|not enough|too little) .*"
    r"(?:pair|data|sample|observation|member|measurement)"
    r"|(?:fewer than|less than|at least|need|needs|requires) (?:two|2)"
    r"|only (?:one|1)|single (?:complete )?pair"
)


def _calculate(
    eligible_member_ids: list[int],
    composite: dict[int, float],
    volume: dict[int, float],
) -> dict:
    # As in the peer comparison tests, identify the public three-input helper.
    module = import_module("ascend.analysis.volume_correlation")
    helpers = [
        fn
        for name, fn in inspect.getmembers(module, inspect.isfunction)
        if not name.startswith("_")
        and fn.__module__ == module.__name__
        and len(inspect.signature(fn).parameters) >= 3
    ]
    assert len(helpers) == 1, helpers
    helper = helpers[0]
    names = list(inspect.signature(helper).parameters)[:3]
    ids = next((name for name in names if "eligible" in name), names[0])
    first, second = (name for name in names if name != ids)
    if "volume" in first or "composite" in second:
        first, second = second, first
    result = helper(**{ids: eligible_member_ids, first: composite, second: volume})
    return asdict(result) if is_dataclass(result) else result


def _field(result: dict, pattern: str):
    """Match the terms in Gate 2 without prescribing new result keys."""
    matches = [
        value for key, value in result.items()
        if re.search(pattern, key.replace("_", " "), re.I)
    ]
    assert len(matches) == 1, result
    return matches[0]


def _assert_result(
    result: dict,
    correlation: float | None,
    recommend: bool,
    pairs: int,
    missing: tuple[int, ...] = (),
) -> None:
    count = _field(result, r"\b(?:pairs?|n)\b")
    assert type(count) is int and count == pairs
    assert sorted(_field(result, r"missing")) == sorted(missing)

    measured = _field(result, r"\b(?:correlation|pearson|r)$")
    if correlation is None:
        assert measured is None
    else:
        assert type(measured) in (float, int)
        assert measured == pytest.approx(correlation)

    # The recommendation may be a flag or the proposed label itself.
    assert any(
        value is True
        or isinstance(value, str) and re.search(r"output[ _-]+ranking", value, re.I)
        for key, value in result.items()
        if re.search(r"output|rank|recommend|label", key, re.I)
    ) is recommend, result


def _assert_reason(result: dict, pattern: str) -> None:
    assert any(
        re.search(pattern, text.replace("_", " ").replace("-", " "), re.I)
        for text in result.values()
        if isinstance(text, str)
    ), result


@pytest.mark.parametrize(
    "volume,composite,correlation,recommend",
    [
        ((1, 2, 3), (4, 8, 12), 1.0, True),
        ((1, 2, 3), (12, 8, 4), -1.0, False),
        ((1, 2, 3), (1, 3, 2), 0.5, False),
        ((1, 2, 3, 4), (2, 1, 4, 3), 0.6, True),
        ((1, 3, 4, 7), (1, 3, 7, 4), 0.52, True),
        # Ranking the measurements first would give 0.6 and change the label.
        ((1, 2, 3, 4), (3, 1, 10, 4), 0.4, False),
        ((1, 2, 3, 4), (1, 6, 3, 2), 0.0, False),
    ],
    ids=[
        "positive", "negative", "at-threshold", "above-threshold",
        "just-above-threshold", "uneven-spacing", "zero",
    ],
)
def test_pearson_and_output_ranking(volume, composite, correlation, recommend) -> None:
    ids = list(range(11, 11 + len(volume)))
    result = _calculate(
        ids,
        dict(zip(ids, composite, strict=True)),
        dict(zip(ids, volume, strict=True)),
    )
    _assert_result(result, correlation, recommend, pairs=len(ids))


def test_only_complete_eligible_pairs_count_including_zero() -> None:
    # Measurements arrive in different orders. Only 21 and 22 belong in r.
    result = _calculate(
        [21, 22, 23],
        {21: 4, 22: 0, 23: 8, 24: 20},
        {22: 2, 21: 0, 24: 10},
    )
    _assert_result(result, -1.0, False, pairs=2, missing=(23,))


def test_missing_composite_does_not_become_zero() -> None:
    result = _calculate([21, 22, 23], {21: 2, 22: 4}, {21: 1, 22: 2, 23: 10})

    _assert_result(result, 1.0, True, pairs=2, missing=(23,))


def test_constant_volume_explains_undefined_correlation() -> None:
    result = _calculate([11, 12, 13], {11: 4, 12: 8, 13: 12}, {11: 7, 12: 7, 13: 7})

    _assert_result(result, None, False, pairs=3)
    _assert_reason(result, NO_VARIATION)


def test_constant_composite_explains_undefined_correlation() -> None:
    result = _calculate([11, 12, 13], {11: 7, 12: 7, 13: 7}, {11: 1, 12: 2, 13: 3})

    _assert_result(result, None, False, pairs=3)
    _assert_reason(result, NO_VARIATION)


def test_one_complete_pair_explains_insufficient_data() -> None:
    # Both series have two readings, but only 11 has both measurements.
    result = _calculate([11, 12, 13], {11: 4, 12: 8}, {11: 1, 13: 3})

    _assert_result(result, None, False, pairs=1, missing=(12, 13))
    _assert_reason(result, INSUFFICIENT_DATA)


def test_single_eligible_member_explains_insufficient_data() -> None:
    result = _calculate([11], {11: 4}, {11: 1})

    _assert_result(result, None, False, pairs=1)
    _assert_reason(result, INSUFFICIENT_DATA)


def test_no_complete_pairs_reports_all_missing_members() -> None:
    result = _calculate([11, 12, 13], {11: 4}, {12: 2})

    _assert_result(result, None, False, pairs=0, missing=(11, 12, 13))
    _assert_reason(result, INSUFFICIENT_DATA + r"|no .*(?:pair|data|measurement)")

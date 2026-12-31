"""Check a composite against measured volume (ANALYSIS_STANDARD.md §1.5, Gate 2)."""

from __future__ import annotations

import decimal
import math
from fractions import Fraction
from typing import Iterable, Mapping

from .peer_comparison import _measurement


def _pearson(
    composites: list[Fraction],
    volumes: list[Fraction],
) -> tuple[float | None, bool, str | None]:
    """Return r, the output-ranking recommendation and any reason r is undefined."""
    n = len(composites)
    if n < 2:
        return None, False, "Insufficient data. Need at least two complete pairs."

    composite_mean = sum(composites) / n
    volume_mean = sum(volumes) / n
    x = [value - composite_mean for value in composites]
    y = [value - volume_mean for value in volumes]
    xx = math.sumprod(x, x)
    yy = math.sumprod(y, y)
    if yy == 0:
        return None, False, "No variation in volume across complete pairs."
    if xx == 0:
        return None, False, "No variation in composite scores across complete pairs."

    # Exact sums preserve differences between adjacent large counts. Compare
    # positive r against the threshold before it can round to exactly 0.5.
    xy = math.sumprod(x, y)
    r_squared = xy * xy / (xx * yy)
    recommend = xy > 0 and r_squared > 0.5**2

    # Take the root before converting to float. Even when r fits, r² may underflow.
    context = decimal.Context()
    ratio = context.divide(r_squared.numerator, r_squared.denominator)
    magnitude = float(context.sqrt(ratio))
    return (-magnitude if xy < 0 else magnitude), recommend, None


def volume_correlation(
    eligible_member_ids: Iterable[int],
    composite_by_id: Mapping[int, float | None],
    volume_by_id: Mapping[int, float | None],
) -> dict:
    """Compute Pearson's r over one complete pair per eligible member.

    Supply comparable measurements keyed by integer member ID. As in peer
    comparisons, absent, null, boolean, unparseable or non-finite readings
    on either side put the ID in ``missing_member_ids`` in roster order.
    A measured zero counts.

    An undefined correlation is None with a reason. Only r > 0.5 recommends
    labeling the composite an output ranking. This comparison precedes
    rounding the returned correlation to a float.
    """
    seen: set[int] = set()
    missing_member_ids: list[int] = []
    composites: list[Fraction] = []
    volumes: list[Fraction] = []
    for member_id in eligible_member_ids:
        if type(member_id) is not int:
            raise ValueError("Each eligible member ID must be an integer")
        if member_id in seen:
            continue
        seen.add(member_id)

        composite = _measurement(composite_by_id.get(member_id))
        volume = _measurement(volume_by_id.get(member_id))
        if composite is None or volume is None:
            missing_member_ids.append(member_id)
            continue
        composites.append(Fraction(composite))
        volumes.append(Fraction(volume))

    correlation, recommend, reason = _pearson(composites, volumes)
    return {
        "correlation": correlation,
        "pair_count": len(composites),
        "missing_member_ids": missing_member_ids,
        "recommend_output_ranking": recommend,
        "reason": reason,
    }

"""Normative history contract, items 6 and 8."""
from pathlib import Path

import pytest

from .git_history_support import History
from .sync_watermark_support import HOUR, START


@pytest.mark.parametrize("settings,width", [({}, 8), ({"git_workers": 2}, 2),
                                            ({"git_workers": 1}, 1)])
def test_in_flight(tmp_path: Path, settings: dict, width: int) -> None:
    """#6,8 Serial defaults waste time, excess readers can overload the machine."""
    ws = History(tmp_path, **settings)
    names = ["orbit", *(f"moon{i}" for i in range(9))]
    for i, name in enumerate(names):
        ws.select(name)
        # Distinct timestamps prevent identical hashes across the empty trees.
        ws.commit(START - (i + 1) * HOUR)
    ws.direct(**{name: {"width": width} for name in names})
    result = ws.data("sync-github")
    assert result["source"]["status"] == "complete", result["source"]
    assert result["results"][0]["commits_count"] == len(names)
    active = set()
    peak = 0
    for event in (tmp_path / "events").read_text().splitlines():
        sign, name = event.split()
        if sign == "+":
            active.add(name)
            peak = max(peak, len(active))
        else:
            active.remove(name)
    assert peak == width

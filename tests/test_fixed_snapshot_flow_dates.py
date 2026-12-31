"""Fixed snapshots measure idle and cycle hours from parsed GitHub replies."""

import json
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ascend.config import AscendConfig
from ascend.db import get_connection, init_db
from ascend.integrations import github
from ascend.integrations.snapshot import take_snapshot
from tests.sync_watermark_support import DAY
from tests.test_review_window_credit import pull

NOW = datetime(2026, 4, 10, tzinfo=UTC)
RUN_AT = datetime(2026, 4, 20, tzinfo=UTC)


@pytest.fixture
def pulls(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    data: list[dict] = []

    def run_cmd(cmd: list[str], **kwargs: object) -> tuple[str, str, int]:
        if cmd[0] == "git":
            assert cmd[3] == "log"
            return "", "", 0
        assert cmd[:3] == ["gh", "pr", "list"]
        state = cmd[cmd.index("--state") + 1].upper()
        fields = cmd[cmd.index("--json") + 1].split(",")
        rows = [
            {key: row.get(key) for key in fields}
            for row in data if row["state"] == state
        ]
        return json.dumps(rows), "", 0

    monkeypatch.setattr(github, "_pr_cache", {})
    monkeypatch.setattr(github, "_run_cmd", run_cmd)
    return data


@pytest.fixture
def flow(pulls: list[dict]) -> Callable[..., dict]:
    def measure(*rows: dict) -> dict:
        pulls.extend(rows)
        prs = github.fetch_prs("sample/widget", NOW - 7 * DAY, until=NOW)
        return github.compute_flow_metrics(prs, now=NOW)

    return measure


def merged(number: int, created: str, at: str) -> dict:
    return {**pull(number, [], merged=True), "createdAt": created, "mergedAt": at}


def test_stale_hours_sum_time_since_each_update(flow) -> None:
    metrics = flow(
        dict(pull(1, []), updatedAt="2026-04-09T18:00:00Z"),
        dict(pull(2, []), updatedAt="2026-04-09T20:30:00Z"),
    )
    assert metrics["stale_hours"] == pytest.approx(9.5)


def test_rotting_includes_seven_days_but_excludes_one_minute_less(flow) -> None:
    metrics = flow(
        dict(pull(1, []), updatedAt="2026-04-03T00:00:00Z"),
        dict(pull(2, []), updatedAt="2026-04-03T00:01:00Z"),
    )
    assert metrics["rotting_prs"] == 1


def test_cycle_p85_interpolates_between_parsed_merges(flow) -> None:
    metrics = flow(
        merged(1, "2026-04-05T00:00:00Z", "2026-04-05T12:00:00Z"),
        merged(2, "2026-04-05T00:00:00Z", "2026-04-05T02:00:00Z"),
    )
    assert metrics["pr_cycle_p85_hours"] == pytest.approx(10.5)


def test_cycle_hours_respect_creation_offset(flow) -> None:
    metrics = flow(merged(1, "2026-04-06T08:00:00+02:00", "2026-04-06T09:00:00Z"))
    assert metrics["pr_cycle_p85_hours"] == pytest.approx(3.0)


def test_parsed_and_raw_requests_give_the_same_flow(flow) -> None:
    opened = dict(pull(1, []), updatedAt="2026-04-03T00:00:00Z")
    landed = merged(2, "2026-04-05T22:00:00Z", "2026-04-06T04:00:00Z")
    parsed = flow(opened, landed)
    raw = github.compute_flow_metrics({"open": [opened], "merged": [landed]}, now=NOW)
    assert parsed == raw


@pytest.mark.parametrize("current_first", [False, True])
def test_cached_open_prs_respect_the_requested_cutoff(
    pulls: list[dict], current_first: bool,
) -> None:
    pulls.extend([
        dict(pull(1, []), updatedAt="2026-04-09T18:00:00Z"),
        merged(2, "2026-04-09T06:00:00Z", "2026-04-09T10:00:00Z"),
    ])
    cutoffs = (RUN_AT, NOW) if current_first else (NOW, RUN_AT)
    prs = {
        until: github.fetch_prs("sample/widget", NOW - DAY, until=until)
        for until in cutoffs
    }
    historical = github.compute_flow_metrics(prs[NOW], now=RUN_AT)
    live = github.compute_flow_metrics(prs[RUN_AT], now=RUN_AT)
    assert (historical["stale_hours"], historical["rotting_prs"]) == (0.0, 0)
    assert historical["pr_cycle_p85_hours"] == pytest.approx(4.0)
    assert (live["stale_hours"], live["rotting_prs"]) == (246.0, 1)


@pytest.mark.parametrize("fold,stale_hours,rotting_prs", [(0, 167.0, 0), (1, 168.0, 1)])
def test_cutoff_distinguishes_repeated_local_hours(
    pulls: list[dict], fold: int, stale_hours: float, rotting_prs: int,
) -> None:
    now = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/Chicago"), fold=fold)
    pulls.append(dict(pull(1, []), updatedAt="2026-10-25T07:30:00Z"))
    prs = github.fetch_prs("sample/widget", now - DAY, until=now)
    metrics = github.compute_flow_metrics(prs, now=now)
    assert (metrics["stale_hours"], metrics["rotting_prs"]) == (stale_hours, rotting_prs)
    other = github.compute_flow_metrics(prs, now=now.replace(fold=1 - fold))
    assert (other["stale_hours"], other["rotting_prs"]) == (0.0, 0)


def stored_metrics(tmp_path: Path, since: datetime, until: datetime | None) -> dict:
    (tmp_path / "widget" / ".git").mkdir(parents=True)
    config = AscendConfig(repos_dir=str(tmp_path), github_org="sample")
    path = tmp_path / "snapshot.db"
    day = since.date().isoformat()
    with closing(init_db(path)) as conn:
        conn.execute("INSERT INTO members (id, name, github) VALUES (1, 'Writer', 'writer')")
        take_snapshot(
            1, "Writer", "writer", conn, config, since=since, until=until,
            date_str=day, skip_linear=True, skip_fetch=True,
        )

    with closing(get_connection(path)) as reader:
        row, = reader.execute(
            "SELECT metrics FROM performance_snapshots WHERE member_id = 1 AND date = ?",
            (day,),
        )
    return json.loads(row["metrics"])


def test_fixed_snapshot_stores_cycle_p85(tmp_path: Path, pulls: list[dict]) -> None:
    pulls.append(merged(1, "2026-04-06T06:00:00Z", "2026-04-06T10:00:00Z"))
    since = datetime(2026, 4, 6, tzinfo=UTC)
    metrics = stored_metrics(tmp_path, since, since + DAY)
    assert metrics["prs_merged"] == 1
    assert metrics["pr_cycle_p85_hours"] == pytest.approx(4.0)


@pytest.mark.parametrize("until,stale_hours,rotting_prs", [
    (NOW, 0.0, 0),
    (RUN_AT, 462.0, 2),
    (None, 462.0, 2),
])
def test_fixed_snapshot_keeps_live_idle_time_out_of_backfills(
    tmp_path: Path, pulls: list[dict], monkeypatch: pytest.MonkeyPatch,
    until: datetime | None, stale_hours: float, rotting_prs: int,
) -> None:
    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return RUN_AT.astimezone(tz) if tz else RUN_AT.replace(tzinfo=None)

    monkeypatch.setattr(github, "datetime", FixedTime)
    # On April 20 the first PR has been idle for 246 hours. The second has
    # been idle for 216 hours and did not even exist on April 9.
    pulls.extend([
        dict(pull(1, []), updatedAt="2026-04-09T18:00:00Z"),
        dict(pull(2, []), createdAt="2026-04-11T00:00:00Z", updatedAt="2026-04-11T00:00:00Z"),
    ])
    metrics = stored_metrics(tmp_path, (until or RUN_AT) - DAY, until)
    assert metrics["open_prs"] == 2
    assert (metrics["stale_hours"], metrics["rotting_prs"]) == (stale_hours, rotting_prs)

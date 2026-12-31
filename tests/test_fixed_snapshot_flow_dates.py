"""Fixed snapshots measure idle and cycle hours from parsed GitHub replies."""

import json
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ascend.config import AscendConfig
from ascend.db import get_connection, init_db
from ascend.integrations import github
from ascend.integrations.snapshot import take_snapshot
from tests.sync_watermark_support import DAY
from tests.test_review_window_credit import pull

NOW = datetime(2026, 4, 10, tzinfo=UTC)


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


def test_fixed_snapshot_stores_cycle_p85(tmp_path: Path, pulls: list[dict]) -> None:
    pulls.append(merged(1, "2026-04-06T06:00:00Z", "2026-04-06T10:00:00Z"))
    (tmp_path / "widget" / ".git").mkdir(parents=True)
    config = AscendConfig(repos_dir=str(tmp_path), github_org="sample")
    path = tmp_path / "snapshot.db"
    since = datetime(2026, 4, 6, tzinfo=UTC)
    day = since.date().isoformat()
    with closing(init_db(path)) as conn:
        conn.execute("INSERT INTO members (id, name, github) VALUES (1, 'Writer', 'writer')")
        take_snapshot(
            1, "Writer", "writer", conn, config, since=since, until=since + DAY,
            date_str=day, skip_linear=True, skip_fetch=True,
        )

    with closing(get_connection(path)) as reader:
        row, = reader.execute(
            "SELECT metrics FROM performance_snapshots WHERE member_id = 1 AND date = ?",
            (day,),
        )
    metrics = json.loads(row["metrics"])
    assert metrics["prs_merged"] == 1
    assert metrics["pr_cycle_p85_hours"] == pytest.approx(4.0)

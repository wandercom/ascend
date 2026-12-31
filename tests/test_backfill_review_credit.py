"""Historical snapshots credit reviews even when the pull request merged later."""

import json
import os
import sys
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ascend import clock, config
from ascend.db import get_connection, init_db
from ascend.integrations import git_history, github
from ascend.integrations.github_window import read_github
from ascend.sync_windows import Window
from tests.sync_watermark_support import DAY, HOUR, gh, utc
from tests.test_integrations import _capture_json, isolated_home as isolated_home
from tests.test_review_window_credit import pull, review
from tests.test_sync_watermark_backfill import rows

AUG10 = datetime(2026, 8, 10, tzinfo=UTC)
AUG11 = AUG10 + DAY
AUG12 = AUG11 + DAY
NOON = AUG12 + 12 * HOUR
SECOND = timedelta(seconds=1)
HANDLES = ("writer", "liri", "vemi", "sprig[bot]")
BACKFILL = ["sync", "backfill", "--days", "2", "--no-linear"]


def submitted(login: str, at: datetime, state: str = "APPROVED") -> dict:
    return {**review(login, state), "submittedAt": at.isoformat()}


def merged(number: int, at: datetime, *reviews: dict) -> dict:
    return {
        **pull(number, list(reviews), merged=True),
        "createdAt": (AUG10 - DAY + number * SECOND).isoformat(),
        "mergedAt": at.isoformat(),
        "updatedAt": at.isoformat(),
    }


@pytest.fixture
def pulls(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    repos = isolated_home / "repos"
    (repos / "orbit" / ".git").mkdir(parents=True)
    config.save_config(config.AscendConfig(
        timezone="UTC", repos_dir=str(repos), github_org="quartz-lab", git_workers=1,
        linear_api_key_env="", slack_bot_token_env="",
    ))
    with closing(init_db(config.DB_PATH)) as conn, conn:
        conn.executemany("INSERT INTO members (name, github) VALUES (?, ?)",
                         [(handle, handle) for handle in HANDLES])

    data: list[dict] = []

    def run_cmd(cmd: list[str], **kwargs: object) -> tuple[str, str, int]:
        if cmd[0] == "git":
            assert cmd[3] == "fetch"
            return "", "", 0
        # Run the existing offline gh so the real reader must search and split capped ranges.
        assert cmd[:3] == ["gh", "pr", "list"]
        assert cmd[cmd.index("--limit") + 1] == "100"
        (isolated_home / "pulls.json").write_text(json.dumps(data))
        with (
            patch.object(Path, "home", return_value=isolated_home),
            patch.object(sys, "argv", cmd),
            # Keep the helper's OUTAGE switch local without changing the process environment.
            patch.object(gh, "os", SimpleNamespace(getenv={}.get)),
            redirect_stdout(StringIO()) as out,
        ):
            gh.main()
        return out.getvalue(), "", 0

    def read_history(repo: Path, *_: object) -> git_history.HistoryRead:
        return git_history.HistoryRead(repo=repo.name)

    monkeypatch.setattr(clock, "now", lambda: NOON)
    monkeypatch.setattr(github, "_run_cmd", run_cmd)
    monkeypatch.setattr(git_history, "read_history", read_history)
    return data


def backfill() -> None:
    snapshots = _capture_json(BACKFILL)
    assert sorted(
        (r["member_name"], r["date"], utc(r["window_start"]), utc(r["window_end"]))
        for r in snapshots
    ) == sorted(
        (handle, day.date().isoformat(), day, day + DAY)
        for handle in HANDLES for day in (AUG10, AUG11)
    )


def activity() -> list[tuple]:
    with closing(get_connection(config.DB_PATH)) as conn:
        return [
            (day, handle, reviews, merges)
            for day, handle, reviews, merges in conn.execute("""
                SELECT date, github, json_extract(metrics, '$.reviews_given'),
                       json_extract(metrics, '$.prs_merged')
                FROM performance_snapshots JOIN members ON members.id = member_id
                ORDER BY date, github
            """) if (reviews, merges) != (0, 0)
        ]


def test_approval_before_a_later_merge(pulls: list[dict]) -> None:
    pulls.append(merged(41, AUG12 + 8 * HOUR, submitted("liri", AUG10 + 14 * HOUR)))
    backfill()
    assert activity() == [("2026-08-10", "liri", 1, 0)]


@pytest.mark.parametrize("outage", ["github", "linear"])
def test_offline_backfill_ignores_inherited_outage(
    pulls: list[dict], monkeypatch: pytest.MonkeyPatch, outage: str,
) -> None:
    monkeypatch.setenv("OUTAGE", outage)
    pulls.extend([
        merged(40, AUG11),
        merged(41, AUG12 + 8 * HOUR, submitted("liri", AUG10 + 14 * HOUR)),
    ])
    backfill()
    assert activity() == [
        ("2026-08-10", "liri", 1, 0),
        ("2026-08-11", "writer", 0, 1),
    ]
    assert os.environ["OUTAGE"] == outage


def test_last_second_review_before_midnight_merge(pulls: list[dict]) -> None:
    pulls.append(merged(42, AUG12, submitted("liri", AUG12 - SECOND)))
    backfill()
    assert activity() == [("2026-08-11", "liri", 1, 0)]


def test_wider_search_keeps_only_historical_merge_events(pulls: list[dict]) -> None:
    pulls.extend([
        merged(40, AUG11),
        merged(42, AUG12, submitted("liri", AUG12 - SECOND)),
        merged(41, AUG12 + 8 * HOUR, submitted("vemi", AUG10)),
        merged(47, AUG12 + 9 * HOUR, submitted("fern", AUG11),
               submitted("vemi", AUG11 + HOUR, "DISMISSED")),
        # A merge can happen while the run is reading repository history.
        merged(45, NOON + SECOND, submitted("vemi", AUG11)),
    ])
    cfg = config.load_config()
    window = Window(since=AUG10, until=AUG12)
    members = [{"github": handle} for handle in HANDLES]
    read = read_github(members, cfg.repos_dir, cfg.github_org, window, NOON, workers=1)
    assert read.status == "complete", read.reason
    assert read.window == Window(since=AUG10, until=AUG12)
    assert [event["pr"]["number"] for event in read.merged] == [40]
    assert sorted((r["reviewer"], r["at"]) for r in read.reviews) == [
        ("liri", AUG12 - SECOND), ("vemi", AUG10),
    ]


def test_first_instant_counts_but_author_and_bot_do_not(pulls: list[dict]) -> None:
    pulls.append(merged(
        43, AUG12 + 5 * HOUR,
        submitted("vemi", AUG10),
        submitted("writer", AUG10 + HOUR, "COMMENTED"),
        submitted("sprig[bot]", AUG11),
    ))
    backfill()
    assert activity() == [("2026-08-10", "vemi", 1, 0)]


def test_only_submissions_inside_the_backfill_count(pulls: list[dict]) -> None:
    pulls.extend([
        merged(45, AUG12 + HOUR, submitted("liri", AUG10 - SECOND), submitted("vemi", AUG12)),
        merged(46, AUG12 + 2 * HOUR, review("liri", "APPROVED"),
               submitted("vemi", AUG11, "CHANGES_REQUESTED")),
    ])
    backfill()
    assert activity() == [("2026-08-11", "vemi", 1, 0)]


def test_repeated_backfill_then_sync_on_merge_day(pulls: list[dict]) -> None:
    pulls.append(merged(
        44, AUG12 + 10 * HOUR,
        submitted("liri", AUG10 + HOUR, "COMMENTED"),
        submitted("vemi", AUG11 + 9 * HOUR),
    ))
    backfill()
    with closing(get_connection(config.DB_PATH)) as conn:
        original = rows(conn)
        assert _capture_json(BACKFILL) == []
        assert rows(conn) == original
        _capture_json(["sync", "--since", "2026-08-12"])
        assert rows(conn)[:len(original)] == original
    assert activity() == [
        ("2026-08-10", "liri", 1, 0),
        ("2026-08-11", "vemi", 1, 0),
        ("2026-08-12", "writer", 0, 1),
    ]


def test_backfill_reads_past_the_pull_request_cap(pulls: list[dict]) -> None:
    for n in range(1, 102):
        approval = submitted("liri", AUG11 + timedelta(minutes=5 * n))
        pulls.append(merged(n, NOON - n * SECOND, approval))
    backfill()
    assert activity() == [("2026-08-11", "liri", 101, 0)]


def assert_unstored(status: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _capture_json(BACKFILL)
    assert exc.value.code == 1
    assert f"github: {status}" in capsys.readouterr().err
    with closing(get_connection(config.DB_PATH)) as conn:
        assert rows(conn) == []


def test_indivisible_second_after_midnight_blocks_backfill(
    pulls: list[dict], capsys: pytest.CaptureFixture[str],
) -> None:
    for n in range(1, 101):
        pulls.append(merged(n, AUG12 + HOUR, submitted("liri", AUG11 + n * SECOND)))
    assert_unstored("incomplete", capsys)


def test_failed_search_for_later_merges_blocks_backfill(
    pulls: list[dict], capsys: pytest.CaptureFixture[str],
) -> None:
    pr = merged(41, AUG12 + 8 * HOUR, submitted("liri", AUG10 + 14 * HOUR))
    pulls.append(pr)
    run_cmd = github._run_cmd

    def fail_late_search(cmd: list[str], **kwargs: int) -> tuple[str, str, int]:
        if "--search" in cmd and gh.matches(pr, cmd[cmd.index("--search") + 1]):
            return "", "repository unavailable", 1
        return run_cmd(cmd, **kwargs)

    with patch.object(github, "_run_cmd", fail_late_search):
        assert_unstored("failed", capsys)

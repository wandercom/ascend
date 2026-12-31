"""Doctor must compare exact watermarks even when their displayed ages match."""

import re
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ascend import clock, config, db, sync_state
from tests.test_cli import _capture, _capture_json
from tests.test_init_command_contract import workspace as workspace

NOW = datetime(2026, 8, 5, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def doctor_workspace(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "now", lambda: NOW)
    cfg = config.AscendConfig(
        repos_dir=str(workspace),
        timezone="UTC",
        anthropic_api_key_env="TEST_UNUSED_KEY",
    )
    config.save_config(cfg)


def _store_watermarks(**marks: str) -> None:
    # Preserve the original offset and fractional seconds for doctor to read.
    with closing(db.init_db(config.DB_PATH)) as conn, conn:
        conn.executemany(
            "INSERT INTO sync_watermarks (source, watermark) VALUES (?, ?)",
            marks.items(),
        )


def test_doctor_json_marks_github_stale_one_second_past_cutoff() -> None:
    _store_watermarks(github="2026-08-03T11:59:59Z")
    github = _capture_json(["doctor"])["watermarks"]["github"]
    assert github["age_hours"] == 48.0
    assert github["stale"] is True


def test_doctor_json_distinguishes_one_microsecond_from_exactly_48_hours() -> None:
    _store_watermarks(
        snapshots="2026-08-03T11:59:59.999999Z",
        linear="2026-08-03T12:00:00Z",
    )
    marks = _capture_json(["doctor"])["watermarks"]
    assert marks["snapshots"]["watermark"] == "2026-08-03T11:59:59.999999+00:00"
    assert marks["snapshots"]["age_hours"] == marks["linear"]["age_hours"] == 48.0
    assert marks["linear"]["stale"] is False
    assert marks["snapshots"]["stale"] is True


def test_watermark_health_uses_microseconds_in_supplied_time() -> None:
    _store_watermarks(github="2026-08-03T12:00:00Z", slack="2026-08-03T12:00:40Z")
    with closing(db.get_connection(config.DB_PATH)) as conn:
        marks = sync_state.watermark_health(conn, now=NOW.replace(microsecond=1))
    assert marks["slack"]["age_hours"] == 47.99
    assert marks["slack"]["stale"] is False
    assert marks["github"]["age_hours"] == 48.0
    assert marks["github"]["stale"] is True


def test_doctor_warns_for_linear_watermark_with_offset() -> None:
    _store_watermarks(linear="2026-08-03T13:59:47+02:00")
    output = _capture(["doctor"])
    assert "[!] linear: 2026-08-03T11:59:47+00:00 — stale, 48h old" in output
    assert "Warning: 1 sync watermark(s) older than 48 hours" in output


def test_doctor_warns_only_for_github_and_slack() -> None:
    _store_watermarks(
        github="2026-08-03T11:59:45Z",
        slack="2026-08-03T11:59:51Z",
        linear="2026-08-03T12:00:00Z",
    )
    output = _capture(["doctor"])
    warnings = re.findall(r"^\s*\[!\] (\w+): .*\bstale\b", output, re.M)
    assert sorted(warnings) == ["github", "slack"]
    assert "[+] linear: 2026-08-03T12:00:00+00:00 (48h old)" in output
    assert "[-] snapshots: never synced" in output
    assert "Warning: 2 sync watermark(s) older than 48 hours" in output

    marks = _capture_json(["doctor"])["watermarks"]
    stale = {name for name, info in marks.items() if info["stale"]}
    assert stale == {"github", "slack"}

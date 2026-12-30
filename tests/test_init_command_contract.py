"""Exercise workspace commands directly against temporary YAML and SQLite files."""

import json
from argparse import Namespace
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from ascend import clock, config, db, sync_state, worktime
from ascend.commands import init


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    home = tmp_path / "workspace"
    paths = {
        "ASCEND_HOME": home,
        "CONFIG_PATH": home / "config.yaml",
        "DB_PATH": home / "ascend.db",
        "HISTORY_DIR": home / "history",
        "TRANSCRIPTS_DIR": home / "transcripts",
        "SCHEDULES_DIR": home / "schedules",
    }
    for name, path in paths.items():
        monkeypatch.setattr(config, name, path)
        monkeypatch.setattr(init, name, path)
    # Audit logging would create history itself and mask a missing init step.
    monkeypatch.setattr(init, "log_operation", lambda *args, **kwargs: None)
    return home


def test_init_preserves_custom_workspace(workspace, capsys):
    init.cmd_init(Namespace(json=True))
    assert workspace.is_dir()
    for directory in ("history", "transcripts", "schedules"):
        assert (workspace / directory).is_dir()
    assert config.CONFIG_PATH.is_file()
    assert json.loads(capsys.readouterr().out)["home"] == str(workspace)

    config.save_config(config.AscendConfig(git_workers=3, timezone="UTC"))
    original = config.CONFIG_PATH.read_bytes()
    init.cmd_init(Namespace(json=True))
    assert config.CONFIG_PATH.read_bytes() == original
    assert json.loads(capsys.readouterr().out) == {
        "status": "initialized",
        "home": str(workspace),
    }


@pytest.fixture
def diagnostic_workspace(workspace, monkeypatch):
    config.save_config(config.AscendConfig(
        repos_dir=str(workspace), timezone="Invalid/Example",
        anthropic_api_key_env="TEST_UNUSED_KEY",
    ))
    config.HISTORY_DIR.mkdir()

    def invalid_zone(cfg):
        raise worktime.TimeError(f"Unknown zone {cfg.timezone}")

    monkeypatch.setattr(worktime, "workspace_zone", invalid_zone)
    now = datetime(2025, 1, 4, 12, tzinfo=UTC)
    monkeypatch.setattr(clock, "now", lambda: now)
    with closing(db.init_db(config.DB_PATH)) as conn:
        sync_state.advance_watermark(conn, "linear", now - timedelta(hours=2))
        sync_state.advance_watermark(conn, "slack", now - timedelta(hours=72))
        conn.commit()


def test_doctor_continues_after_invalid_zone(diagnostic_workspace, capsys):
    init.cmd_doctor(Namespace(json=True))
    report = json.loads(capsys.readouterr().out)
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["Time zone"]["status"] == "invalid"
    assert checks["Time zone"]["detail"] == "Unknown zone Invalid/Example"
    assert checks["History directory"]["status"] == "ok"
    assert checks["Repos directory"]["status"] == "ok"
    never = {"watermark": None, "age_hours": None, "stale": False}
    assert report["watermarks"] == {
        "github": never,
        "linear": {"watermark": "2025-01-04T10:00:00+00:00", "age_hours": 2, "stale": False},
        "slack": {"watermark": "2025-01-01T12:00:00+00:00", "age_hours": 72, "stale": True},
        "snapshots": never,
    }


def test_doctor_warns_only_for_stale_sync(diagnostic_workspace, capsys):
    init.cmd_doctor(Namespace(json=False))
    output = capsys.readouterr().out
    assert "[-] github: never synced" in output
    assert "[+] linear: 2025-01-04T10:00:00+00:00 (2h old)" in output
    assert "[!] slack: 2025-01-01T12:00:00+00:00 — stale, 72h old" in output
    assert "Warning: 1 sync watermark(s) older than 48 hours" in output
    assert "ascend sync" in output


def test_config_set_returns_stored_integer(workspace, capsys):
    init.cmd_config_set(Namespace(key="git_workers", value="5", json=True))
    result = json.loads(capsys.readouterr().out)
    assert result["key"] == "git_workers"
    assert type(result["value"]) is int
    assert result["value"] == config.load_config().git_workers == 5


def test_config_set_unknown_key_leaves_file_unchanged(workspace, capsys):
    config.save_config(config.AscendConfig(git_workers=3))
    original = config.CONFIG_PATH.read_bytes()
    init.cmd_config_set(Namespace(key="unknown_setting", value="5", json=False))
    output = capsys.readouterr().out
    assert "Error:" in output
    assert "Unknown config key: unknown_setting" in output
    assert config.CONFIG_PATH.read_bytes() == original

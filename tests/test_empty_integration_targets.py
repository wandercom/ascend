"""Blank Linear and Slack targets in config set, YAML and offline sync."""

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from ascend.config import load_config, set_config_value
from ascend.integrations import linear, slack
from tests.test_config import config_path as config_path
from tests.test_reports import _capture_json, _init_with_member, isolated_home as isolated_home


@pytest.mark.parametrize("key, value", [("slack_channels", ""), ("linear_team_ids", ", ,")])
def test_config_set_clears_targets(isolated_home: Path, key: str, value: str) -> None:
    path = isolated_home / "config.yaml"
    path.write_text(f"{key}: [cedar]\nmanager_name: ' Rowan Vale '\n")

    result = _capture_json(["config", "set", key, value])

    stored = yaml.safe_load(path.read_text())
    assert stored[key] == []
    assert stored["manager_name"] == " Rowan Vale "
    assert result["value"] == []
    loaded = load_config(path)
    assert getattr(loaded, key) == []
    assert loaded.manager_name == " Rowan Vale "


@pytest.mark.parametrize(
    "key, value, expected",
    [
        ("slack_channels", " fern, ,brook, ", ["fern", "brook"]),
        ("linear_team_ids", " Mist-2, ,Dew-1, ", ["Mist-2", "Dew-1"]),
        ("linear_team_id", " \t ", ""),
        ("linear_team_id", " Mist-2 ", "Mist-2"),
    ],
)
def test_set_trimmed_targets(
    config_path: Path, key: str, value: str, expected: list[str] | str,
) -> None:
    cfg = set_config_value(key, value, config_path)
    assert getattr(cfg, key) == expected
    assert yaml.safe_load(config_path.read_text())[key] == expected


def test_load_linear_team_ids(config_path: Path) -> None:
    config_path.write_text("linear_team_ids: [' east ', '', ' west ']\n")
    assert load_config(config_path).linear_team_ids == ["east", "west"]


def test_load_linear_team_spelling_and_order(config_path: Path) -> None:
    config_path.write_text(
        "linear_team_id: ' Pine-3 '\n"
        "linear_team_ids: [' Mist-2 ', '   ', ' Dew-1 ']\n"
    )
    cfg = load_config(config_path)
    assert cfg.linear_team_id == "Pine-3"
    assert cfg.linear_team_ids == ["Mist-2", "Dew-1"]


def test_load_slack_channels(config_path: Path) -> None:
    config_path.write_text("slack_channels: [' #fern ', '   ', ' #brook ']\n")
    assert load_config(config_path).slack_channels == ["#fern", "#brook"]


def test_sync_linear_without_a_team(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_with_member()
    (isolated_home / "config.yaml").write_text("linear_team_id: '   '\nlinear_team_ids: []\n")
    monkeypatch.setenv("LINEAR_API_KEY", "fixture")

    with patch.object(linear, "fetch_recent_issues", return_value=[]) as fetch:
        result = _capture_json(["sync", "linear"])

    fetch.assert_not_called()
    assert result["source"]["status"] == "not_configured"


def test_sync_slack_without_channels(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_with_member()
    (isolated_home / "config.yaml").write_text("slack_channels: ['', '   ', ' \t ']\n")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "fixture")

    with patch.object(slack, "fetch_channel_activity", return_value={}) as fetch:
        result = _capture_json(["sync", "slack"])

    fetch.assert_not_called()
    assert result["source"]["status"] == "not_configured"

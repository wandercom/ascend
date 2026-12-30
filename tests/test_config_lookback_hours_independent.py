"""Tests for the default collection window in config.yaml."""

import re

import pytest
import yaml

from ascend.config import ConfigError, load_config, set_config_value


KEY = "default_lookback_hours"


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("# Existing settings\ndefault_lookback_hours: 48\n")
    return path


@pytest.mark.parametrize("value", ["24", "1"])
def test_set_lookback_hours(config_path, value):
    cfg = set_config_value(KEY, value, config_path)
    assert cfg.default_lookback_hours == int(value)

    stored = yaml.safe_load(config_path.read_text())
    assert isinstance(stored[KEY], int) and not isinstance(stored[KEY], bool)
    assert stored[KEY] == int(value)
    assert load_config(config_path).default_lookback_hours == int(value)


def assert_lookback_error(error, value):
    message = str(error)
    if value in ("0", "-100"):
        assert isinstance(error, ConfigError)
        assert len(message.splitlines()) == 1
    assert KEY in message
    assert re.search(rf"(?<![\w.-]){re.escape(value)}(?![\w.])", message)


@pytest.mark.parametrize("value", ["0", "-100", "abc", "1.5"])
def test_reject_invalid_lookback_hours(config_path, value):
    original = config_path.read_bytes()
    with pytest.raises(ValueError) as exc:
        set_config_value(KEY, value, config_path)

    assert config_path.read_bytes() == original
    assert_lookback_error(exc.value, value)


@pytest.mark.parametrize("value", ["0", "-100", "abc", "1.5"])
def test_load_invalid_lookback_hours(config_path, value):
    config_path.write_text(f"{KEY}: {value}\n")
    original = config_path.read_bytes()
    with pytest.raises(ValueError) as exc:
        load_config(config_path)

    assert config_path.read_bytes() == original
    assert_lookback_error(exc.value, value)


@pytest.mark.parametrize("value", ["24", '"24"', "24.0"])
def test_load_whole_lookback_hours(config_path, value):
    config_path.write_text(f"{KEY}: {value}\n")
    hours = load_config(config_path).default_lookback_hours
    assert isinstance(hours, int)
    assert hours == 24


def test_load_zero_float_lookback(config_path):
    config_path.write_text(f"{KEY}: 0.0\n")
    with pytest.raises(ConfigError) as exc:
        load_config(config_path)
    assert len(str(exc.value).splitlines()) == 1
    assert_lookback_error(exc.value, "0.0")


def test_invalid_lookback_before_yaml_parsing(config_path):
    config_path.write_text("model: [\n")
    original = config_path.read_bytes()
    with pytest.raises(ValueError) as exc:
        set_config_value(KEY, "abc", config_path)
    assert_lookback_error(exc.value, "abc")
    with pytest.raises(yaml.YAMLError):
        set_config_value(KEY, "24", config_path)
    assert config_path.read_bytes() == original


@pytest.mark.parametrize("value", ["24", "abc"])
def test_bad_git_workers_with_lookback(config_path, value):
    config_path.write_text(f"{KEY}: {value}\ngit_workers: 0\n")
    with pytest.raises(ConfigError, match="git_workers") as exc:
        load_config(config_path)
    assert len(str(exc.value).splitlines()) == 1
    assert "got 0" in str(exc.value)

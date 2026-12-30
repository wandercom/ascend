"""Independent checks for configuration and JSON output."""

import json

import pytest
import yaml

from ascend.config import load_config, set_config_value
from ascend.output import print_json


@pytest.fixture
def config_path(tmp_path):
    return tmp_path / "config.yaml"


@pytest.fixture
def malformed_config(config_path):
    config_path.write_bytes(b"repos_dir: /test\r\n  bad_indent: value\r\n")
    return config_path


def test_load_config_preserves_malformed_yaml(malformed_config):
    original = malformed_config.read_bytes()
    with pytest.raises(yaml.YAMLError):
        load_config(malformed_config)
    assert malformed_config.read_bytes() == original


def test_set_config_value_preserves_malformed_yaml(malformed_config):
    original = malformed_config.read_bytes()
    with pytest.raises(yaml.YAMLError):
        set_config_value("model", "new-model", malformed_config)
    assert malformed_config.read_bytes() == original


def test_print_json_nested_indentation(capsys):
    data = {"key": "value", "nested": {"a": 1}}
    print_json(data)

    output = capsys.readouterr().out
    assert json.loads(output) == data
    assert output == json.dumps(data, indent=2, default=str) + "\n"


@pytest.mark.parametrize(
    "value, expected",
    [("24", 24), ("0", 0), ("-100", -100), ("abc", ValueError)],
)
def test_default_lookback_hours_current_behavior(config_path, value, expected):
    if expected is ValueError:
        with pytest.raises(ValueError):
            set_config_value("default_lookback_hours", value, config_path)
        assert not config_path.exists()
        return

    cfg = set_config_value("default_lookback_hours", value, config_path)
    assert cfg.default_lookback_hours == expected
    assert yaml.safe_load(config_path.read_bytes())["default_lookback_hours"] == expected
    assert load_config(config_path).default_lookback_hours == expected

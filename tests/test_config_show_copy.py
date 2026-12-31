"""Configuration output and clipboard copies through both CLI spellings."""

import json
import re
import subprocess
from unittest.mock import patch

import pytest

from ascend.audit import read_audit
from ascend.cli import main
from ascend.commands import init
from ascend.config import AscendConfig, save_config
from tests.test_cli import _capture, isolated_home as isolated_home
from tests.test_delivery_pip_output import clipboard as clipboard


def _show(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    before = len(read_audit())
    # Count loads through both the config module and the handler's imported name.
    with (
        patch("ascend.config.load_config", wraps=init.load_config) as load,
        patch.object(init, "load_config", load),
        patch.object(init, "cmd_config_show", wraps=init.cmd_config_show) as show,
    ):
        assert main(argv) in (None, 0)
    show.assert_called_once()
    load.assert_called_once()
    assert [entry["command"] for entry in read_audit()[before:]] == ["config show"]
    output = capsys.readouterr().out
    assert output.endswith("\n")
    return output.removesuffix("\n")


def test_config_show_copies_plain_text(
    clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    save_config(AscendConfig(github_org="ridge-lab"))
    expected = _capture(["config", "show"]).removesuffix("\n")
    assert clipboard == []

    output = _show(["config", "show", "--copy"], capsys)
    assert output == expected
    assert "github_org: ridge-lab" in output
    assert clipboard == [output]


def test_config_show_copies_json(
    clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = AscendConfig(slack_channels=["reed", "pine"])
    save_config(cfg)
    expected = _capture(["config-show", "--json"]).removesuffix("\n")
    assert clipboard == []

    output = _show(["config-show", "--json", "--copy"], capsys)
    assert output == expected
    assert json.loads(output) == cfg.model_dump()
    assert clipboard == [output]


def test_config_show_copies_complete_plain_text_on_color_terminal(
    clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    save_config(AscendConfig(manager_name="Savi Vale"))
    expected = _capture(["config-show"]).removesuffix("\n")
    assert clipboard == []

    with patch("sys.stdout.isatty", return_value=True):
        output = _show(["config-show", "--copy"], capsys)
    assert re.sub(r"\x1b\[[0-9;]*m", "", output) == expected
    assert "manager_name: Savi Vale" in expected
    assert clipboard == [expected]
    assert "\x1b" not in clipboard[0]


def test_config_show_prints_json_and_audits_once_on_copy_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = AscendConfig(git_workers=3)
    save_config(cfg)
    failure = subprocess.CompletedProcess(["pbcopy"], 1)
    with patch("subprocess.run", return_value=failure) as copy:
        output = _show(["config", "show", "--json", "--copy"], capsys)
    copy.assert_called_once()
    assert copy.call_args.args[0] == ["pbcopy"]
    assert copy.call_args.kwargs["input"] == output.encode("utf-8")
    assert json.loads(output) == cfg.model_dump()

"""Configuration output and clipboard copies through both CLI spellings."""

import json
import re
import subprocess
from concurrent.futures import Future, ThreadPoolExecutor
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


@pytest.fixture
def peer_pool(schedule: str, monkeypatch: pytest.MonkeyPatch) -> ThreadPoolExecutor:
    if schedule == "delayed":
        result = Future.result

        def delayed_result(future: Future[int | None], timeout: float | None = None) -> int | None:
            # Model a peer that finishes after any deadline, without sleeping.
            if timeout is not None:
                raise TimeoutError
            return result(future)

        monkeypatch.setattr(Future, "result", delayed_result)

    return ThreadPoolExecutor(max_workers=1)


@pytest.mark.parametrize("copy", [False, True], ids=["no-copy", "copy"])
@pytest.mark.parametrize("options", [(), ("--json",)], ids=["text", "json"])
@pytest.mark.parametrize("schedule", ["concurrent", "nested", "delayed"])
def test_config_show_keeps_concurrent_command_output_separate(
    copy: bool, options: tuple[str, ...], schedule: str, peer_pool: ThreadPoolExecutor,
    clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    nested = schedule == "nested"
    cfg = AscendConfig(github_org="ridge-lab")
    save_config(cfg)
    argv = ["config-show", *options]
    expected = _capture(argv)
    load_config = init.load_config

    def load_during_set() -> AscendConfig:
        current = load_config()
        # Finish another CLI call between reading and printing this configuration.
        command = ["config", "set", "github_org", "pine-lab", *options]
        result = main(command) if nested else pool.submit(main, command).result()
        assert result in (None, 0)
        # The other command's output must already be visible to its caller.
        peer_output = capsys.readouterr().out
        if options:
            assert json.loads(peer_output) == {"key": "github_org", "value": "pine-lab"}
        else:
            assert peer_output == "Set `github_org` = `pine-lab`\n"
        return current

    if copy:
        argv.append("--copy")
    with peer_pool as pool, patch.object(init, "load_config", load_during_set):
        assert main(argv) in (None, 0)

    output = capsys.readouterr().out
    assert clipboard == ([expected.removesuffix("\n")] if copy else [])
    assert output == expected
    if options:
        assert json.loads(output) == cfg.model_dump()
    else:
        assert "github_org: ridge-lab" in output
    assert [entry["command"] for entry in read_audit()] == [
        "config show", "config set", "config show",
    ]


@pytest.mark.parametrize("schedule", ["concurrent", "delayed"])
def test_overlapping_config_show_copies_keep_their_own_snapshots(
    peer_pool: ThreadPoolExecutor, clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    first = AscendConfig(github_org="ridge-lab")
    second = AscendConfig(github_org="pine-lab")
    save_config(first)
    load_config = init.load_config
    original = init.render_output

    def load_during_copy() -> AscendConfig:
        current = load_config()
        if current == first:
            save_config(second)
            peer = pool.submit(main, ["config", "show", "--json", "--copy"])
            result = peer.result()
            assert result in (None, 0)
        return current

    with peer_pool as pool, patch.object(init, "load_config", load_during_copy):
        assert main(["config-show", "--json", "--copy"]) in (None, 0)

    assert init.render_output is original
    assert [json.loads(text) for text in clipboard] == [second.model_dump(), first.model_dump()]
    assert capsys.readouterr().out == "".join(text + "\n" for text in clipboard)
    assert [entry["command"] for entry in read_audit()] == ["config show", "config show"]


@pytest.mark.parametrize("options", [(), ("--json",)], ids=["text", "json"])
def test_config_show_error_leaves_next_command_output_alone(
    options: tuple[str, ...], clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    original = init.print_report, init.render_output
    init.CONFIG_PATH.write_text("git_workers: 0\n")
    with pytest.raises(SystemExit) as error:
        main(["config", "show", *options, "--copy"])
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "config key git_workers" in captured.err
    assert (init.print_report, init.render_output) == original
    assert read_audit() == []
    assert clipboard == []

    assert main(["config", "set", "git_workers", "3", *options]) in (None, 0)
    output = capsys.readouterr().out
    if options:
        assert json.loads(output) == {"key": "git_workers", "value": 3}
    else:
        assert output == "Set `git_workers` = `3`\n"
    assert clipboard == []


def test_config_show_copies_complete_plain_text_on_color_terminal(
    clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    save_config(AscendConfig(manager_name="Savi Vale"))
    expected = _capture(["config-show"]).removesuffix("\n")
    assert clipboard == []

    with patch("sys.stdout.isatty", return_value=True):
        terminal = _show(["config-show"], capsys)
        assert "\x1b[" in terminal
        assert clipboard == []
        output = _show(["config-show", "--copy"], capsys)
    assert output == terminal
    assert re.sub(r"\x1b\[[0-9;]*m", "", output) == expected
    assert "manager_name: Savi Vale" in expected
    assert clipboard == [expected]
    assert "\x1b" not in clipboard[0]


@pytest.mark.parametrize("options", [(), ("--json",)], ids=["text", "json"])
def test_config_show_yaml_surrogate_preserves_printed_output(
    options: tuple[str, ...], clipboard: list[str],
) -> None:
    # A YAML escape can be printable on the caller's stream but invalid in UTF-8.
    init.CONFIG_PATH.write_text('manager_name: "Vale \\uDCFF"\n')
    argv = ["config", "show", *options]
    expected = _capture(argv)
    assert clipboard == []
    output = _capture([*argv, "--copy"])
    assert output == expected
    assert [entry["command"] for entry in read_audit()] == ["config show", "config show"]
    if options:
        assert json.loads(output)["manager_name"] == "Vale \udcff"
        assert clipboard == [output.removesuffix("\n")]
    else:
        assert "manager_name: Vale \udcff" in output
        assert clipboard == []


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

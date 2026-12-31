"""Offline doctor diagnostics for optional Linear and Slack credentials."""

import json
from pathlib import Path

import pytest

from ascend import config, db
from ascend.cli import main
from tests.test_init_command_contract import workspace as workspace

ISSUE_KEY = "fabricated-issue-key"
CHAT_TOKEN = "fabricated-chat-token"
AI_KEY = "fabricated-ai-key"


@pytest.fixture(autouse=True)
def doctor_workspace(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("Doctor must not contact a provider")

    monkeypatch.setattr("socket.getaddrinfo", unexpected)
    monkeypatch.setattr("socket.socket.connect", unexpected)
    monkeypatch.setattr("subprocess.Popen", unexpected)
    for name in (
        "ASCEND_ANTHROPIC_API_KEY", "LINEAR_API_KEY", "SLACK_BOT_TOKEN",
        "DEMO_ISSUE_KEY", "DEMO_CHAT_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)

    config.save_config(config.AscendConfig(repos_dir=str(workspace)))
    config.HISTORY_DIR.mkdir()
    db.init_db(config.DB_PATH).close()


def _doctor(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[str, str]:
    assert main(["doctor", *args]) in (None, 0)
    captured = capsys.readouterr()
    for value in (ISSUE_KEY, CHAT_TOKEN, AI_KEY):
        assert value not in captured.out
        assert value not in captured.err
    return captured.out, captured.err


def _checks(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    output, _ = _doctor(capsys, "--json")
    return json.loads(output)["checks"]


def _check(checks: list[dict], provider: str) -> tuple[str, str]:
    rows = [row for row in checks if provider.lower() in row["name"].lower()]
    assert len(rows) == 1, provider
    return rows[0]["detail"], rows[0]["status"]


def _text_status(output: str, provider: str, variable: str) -> str:
    rows = [line for line in output.splitlines() if f"({variable})" in line]
    assert len(rows) == 1, variable
    name, _, result = rows[0].partition(":")
    assert provider.lower() in name.lower()
    return result.partition("(")[0].strip()


def test_doctor_missing_integration_keys(capsys: pytest.CaptureFixture[str]) -> None:
    checks = _checks(capsys)
    assert _check(checks, "Linear") == ("LINEAR_API_KEY", "not set")
    assert _check(checks, "Slack") == ("SLACK_BOT_TOKEN", "not set")


@pytest.mark.parametrize("variable", ["LINEAR_API_KEY", "DEMO_ISSUE_KEY"])
def test_doctor_only_linear_key_set(
    variable: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config.set_config_value("linear_api_key_env", variable)
    monkeypatch.setenv(variable, ISSUE_KEY)
    checks = _checks(capsys)
    assert _check(checks, "Linear") == (variable, "set")
    assert _check(checks, "Slack") == ("SLACK_BOT_TOKEN", "not set")
    output, _ = _doctor(capsys)
    assert _text_status(output, "Linear", variable) == "set"
    assert _text_status(output, "Slack", "SLACK_BOT_TOKEN") == "not set"


@pytest.mark.parametrize("variable", ["SLACK_BOT_TOKEN", "DEMO_CHAT_TOKEN"])
def test_doctor_only_slack_token_set(
    variable: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config.set_config_value("slack_bot_token_env", variable)
    monkeypatch.setenv(variable, CHAT_TOKEN)
    checks = _checks(capsys)
    assert _check(checks, "Linear") == ("LINEAR_API_KEY", "not set")
    assert _check(checks, "Slack") == (variable, "set")
    output, _ = _doctor(capsys)
    assert _text_status(output, "Linear", "LINEAR_API_KEY") == "not set"
    assert _text_status(output, "Slack", variable) == "set"


def test_doctor_ignores_default_slack_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config.set_config_value("slack_bot_token_env", "DEMO_CHAT_TOKEN")
    monkeypatch.setenv("SLACK_BOT_TOKEN", CHAT_TOKEN)
    checks = _checks(capsys)
    assert _check(checks, "Slack") == ("DEMO_CHAT_TOKEN", "not set")
    output, _ = _doctor(capsys)
    assert _text_status(output, "Slack", "DEMO_CHAT_TOKEN") == "not set"


def test_doctor_ignores_default_linear_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config.set_config_value("linear_api_key_env", "DEMO_ISSUE_KEY")
    monkeypatch.setenv("LINEAR_API_KEY", ISSUE_KEY)
    checks = _checks(capsys)
    assert _check(checks, "Linear") == ("DEMO_ISSUE_KEY", "not set")
    output, _ = _doctor(capsys)
    assert _text_status(output, "Linear", "DEMO_ISSUE_KEY") == "not set"


@pytest.fixture
def custom_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    config.set_config_value("linear_api_key_env", "DEMO_ISSUE_KEY")
    config.set_config_value("slack_bot_token_env", "DEMO_CHAT_TOKEN")
    config.set_config_value("linear_team_ids", "demo-team")
    config.set_config_value("slack_channels", "demo-channel")
    monkeypatch.setenv("DEMO_ISSUE_KEY", ISSUE_KEY)
    monkeypatch.setenv("DEMO_CHAT_TOKEN", CHAT_TOKEN)


def test_doctor_custom_keys_json(custom_keys: None, capsys: pytest.CaptureFixture[str]) -> None:
    checks = _checks(capsys)
    assert _check(checks, "Linear") == ("DEMO_ISSUE_KEY", "set")
    assert _check(checks, "Slack") == ("DEMO_CHAT_TOKEN", "set")


def test_doctor_custom_keys_text(custom_keys: None, capsys: pytest.CaptureFixture[str]) -> None:
    output, _ = _doctor(capsys)
    assert _text_status(output, "Linear", "DEMO_ISSUE_KEY") == "set"
    assert _text_status(output, "Slack", "DEMO_CHAT_TOKEN") == "set"


def test_doctor_missing_optional_keys_are_informational(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ASCEND_ANTHROPIC_API_KEY", AI_KEY)
    output, errors = _doctor(capsys)
    assert _text_status(output, "Anthropic", "ASCEND_ANTHROPIC_API_KEY") == "set"
    assert _text_status(output, "Linear", "LINEAR_API_KEY") == "not set"
    assert _text_status(output, "Slack", "SLACK_BOT_TOKEN") == "not set"
    report = (output + errors).replace(str(config.ASCEND_HOME), "<workspace>").lower()
    assert "checks failed" not in report
    assert "initialization failed" not in report
    assert "not initialized" not in report
    assert "ascend init" not in report

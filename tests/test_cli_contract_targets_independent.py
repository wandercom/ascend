"""Independent checks for lazy CLI dispatch and documented defaults."""

import argparse
import re
import sys
from unittest.mock import Mock, patch

import pytest

from ascend.cli import _build_parser, main
from tests.src_ascend_cli import contract_test


_COMMANDS = next(
    action.choices
    for action in _build_parser()._actions
    if isinstance(action, argparse._SubParsersAction)
)

# Supply required arguments and exercise non-default values on the affected routes.
_ARGS = {
    "config-set": ["timezone", "UTC"],
    "roster-list": ["--team", "group", "--json"],
    "roster-add": ["member"],
    "roster-edit": ["member"],
    "roster-show": ["member"],
    "roster-flag": ["member", "oncall"],
    "roster-unflag": ["member", "oncall"],
    "roster-search": ["query"],
    "roster-import": ["members.csv"],
    "team-list": ["--json"],
    "team-create": ["group"],
    "team-add": ["group", "member"],
    "team-show": ["group"],
    "meeting-ingest": ["notes.txt"],
    "meeting-list": ["--member", "member"],
    "meeting-show": ["12"],
    "meeting-search": ["query"],
    "meeting-item-close": ["13"],
    "meeting-prep": ["member"],
    "report-delivery": ["--evidence", "evidence.json"],
    "report-custom": ["Show progress"],
    "plan-goal-create": ["Improve coverage", "--target", "85", "--json"],
    "plan-goal-update": ["14", "--value", "42"],
    "plan-pip-create": ["member"],
    "plan-pip-show": ["member"],
    "plan-career": ["member"],
    "coach-analyze": ["member"],
    "coach-star": [
        "member", "--situation", "delay", "--task", "review",
        "--action", "tested", "--result", "ready",
    ],
    "coach-suggest": ["member"],
    "coach-investigate": ["15", "--why", "delay", "--verdict", "context"],
    "schedule-add": ["daily", "sync snapshot", "--daily"],
    "schedule-remove": ["daily"],
    "schedule-run": ["daily"],
    "schedule-enable": ["daily"],
    "schedule-disable": ["daily"],
}

_MODULES = {
    "doctor": "init",
    "config-show": "init",
    "config-set": "init",
    "report-delivery": "delivery",
    "report-analysis": "coach",
}


@pytest.mark.parametrize("command", [name for name in _COMMANDS if name != "tui"])
def test_command_calls_handler_once_with_parsed_arguments(command):
    args = _ARGS.get(command, [])
    expected = _build_parser().parse_args([command, *args])
    module = _MODULES.get(command, command.split("-")[0])
    target = f"ascend.commands.{module}.cmd_{command.replace('-', '_')}"
    words = command.split("-") if command != "meeting-item-close" else ["meeting", "item-close"]

    with patch(target) as handler:
        main([*words, *args])

    handler.assert_called_once_with(expected)


def test_tui_runs_app_once(monkeypatch):
    app = Mock(spec=["AscendApp"])
    monkeypatch.setitem(sys.modules, "ascend.tui.app", app)
    main(["tui"])
    app.AscendApp.assert_called_once_with()
    app.AscendApp.return_value.run.assert_called_once_with()


@pytest.mark.parametrize(
    "command,option",
    [
        (name, action)
        for name, parser in _COMMANDS.items()
        for action in parser._actions
        if "--days" in action.option_strings
    ],
)
def test_days_matches_option_help(command, option):
    match = re.search(r"default:\s*(\d+)\b", option.help or "")
    assert match, f"{command} --days has no documented default"
    parsed = _build_parser().parse_args([command, *_ARGS.get(command, [])])
    assert parsed.days == int(match.group(1))


# Dispatch itself already works on the base revision. Exercise the affected
# contracts too so a stale patch target fails even when main() is unchanged.
@pytest.mark.parametrize(
    "case",
    [
        contract_test.TestMain().test_main_recognized_command_invokes_handler,
        contract_test.TestMain().test_main_with_none_argv,
        contract_test.TestMain().test_main_rewriting_integration,
        contract_test.TestMain().test_main_command_with_arguments,
        contract_test.TestMain().test_main_different_command,
        contract_test.TestMain().test_main_meeting_command,
        contract_test.TestMain().test_main_three_word_command_routing,
        contract_test.TestIntegration().test_full_pipeline_roster_list,
        contract_test.TestIntegration().test_full_pipeline_plan_goal_create,
        contract_test.TestIntegration().test_tui_command_integration,
        contract_test.TestBuildParser().test_build_parser_default_days_value,
    ],
    ids=lambda case: case.__name__,
)
def test_cli_contract(case):
    case()

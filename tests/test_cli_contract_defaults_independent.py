"""Check the CLI's published day windows and lazy command dispatch."""

import argparse
import json
import re
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ascend import cli


CONTRACT = Path(__file__).resolve().parents[1] / "contracts" / "src_ascend_cli"
SPEC = json.loads((CONTRACT / "interface.json").read_text())
DAYS = {
    "sync-backfill": 30,
    "report-performance": 30,
    "report-team": 30,
    "report-progress": 30,
    "report-git": 30,
    "report-dashboard": 30,
    "report-custom": 30,
    "report-analysis": 90,
    "coach-outliers": 90,
}


def day_defaults(invariants):
    """Read lists of command names with the number before or after each list."""
    defaults = {}
    for line in invariants:
        if "days" not in line.lower() and "default" not in line.lower():
            continue
        for clause in re.split(r"[;.\n]", line):
            tokens = re.findall(r"\b(?:\d+|[a-z]+(?:-[a-z]+)+)\b", clause.lower())
            if not any(token.isdigit() for token in tokens):
                continue
            if not tokens[0].isdigit():
                tokens.reverse()
            value = None
            for token in tokens:
                if token.isdigit():
                    value = int(token)
                else:
                    assert value is not None, clause
                    assert token not in defaults, clause
                    defaults[token] = value
    return defaults


@pytest.mark.parametrize(
    "lines",
    [
        SPEC["invariants"],
        (CONTRACT / "interface.py").read_text().splitlines(),
    ],
    ids=["json", "python"],
)
def test_published_day_windows(lines):
    assert day_defaults(lines) == DAYS
    text = "\n".join(lines)
    for commit in ("bfd3157", "0a038a1"):
        assert commit in text


def parser_commands():
    parser = cli._build_parser()
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return commands.choices


def day_actions():
    return {
        name: action
        for name, subparser in parser_commands().items()
        for action in subparser._actions
        if action.dest == "days"
    }


def test_every_days_destination_has_a_contract():
    assert day_actions().keys() == DAYS.keys()
    assert day_defaults(SPEC["invariants"]).keys() == day_actions().keys()


def test_stale_entry_is_visible():
    assert day_defaults(["--days defaults to 30 for report-team, report-stale."]) == {
        "report-team": 30,
        "report-stale": 30,
    }


@pytest.mark.parametrize("command", DAYS)
def test_days_default(command):
    expected = day_defaults(SPEC["invariants"])
    assert command in expected
    assert expected[command] == DAYS[command]
    assert day_actions()[command].default == expected[command]
    args = cli._build_parser().parse_args([command, *ARGUMENTS.get(command, [])])
    assert args.days == expected[command]


@pytest.mark.parametrize("command", DAYS)
@pytest.mark.parametrize("columns", [120, 40])
def test_days_help(command, columns, capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", str(columns))
    action = day_actions()[command]
    assert "--days" in action.option_strings
    assert re.findall(r"default:\s*(\d+)\b", action.help, re.I) == [str(DAYS[command])]
    with pytest.raises(SystemExit) as result:
        cli.main([command, "--help"])
    assert result.value.code == 0
    output = capsys.readouterr().out
    # Join indented help continuations without merging adjacent options.
    output = re.sub(r"\n +(?=[^\s-])", " ", output)
    assert re.findall(r"^\s*--days\s+\S+.*?default:\s*(\d+)\b", output, re.I | re.M) == [
        str(DAYS[command])
    ]


HANDLERS = {
    handler.removeprefix("cmd_").replace("_", "-"): f"{module}.{handler}"
    for module, handlers in SPEC["dependency_contracts"].items()
    for handler in handlers
    if handler.startswith("cmd_")
}
# Commands added after the original dependency list.
HANDLERS.update({
    "report-delivery": "ascend.commands.delivery.cmd_report_delivery",
    "report-analysis": "ascend.commands.coach.cmd_report_analysis",
    "coach-outliers": "ascend.commands.coach.cmd_coach_outliers",
    "coach-investigate": "ascend.commands.coach.cmd_coach_investigate",
    "coach-audit": "ascend.commands.coach.cmd_coach_audit",
})
ARGUMENTS = {
    "config-set": ["default_lookback_hours", "24"],
    "roster-add": ["sample"],
    "roster-edit": ["7", "--name", "sample"],
    "roster-show": ["7"],
    "roster-flag": ["7", "pto"],
    "roster-unflag": ["7", "pto"],
    "roster-search": ["sample"],
    "roster-import": ["sample.csv"],
    "team-create": ["sample"],
    "team-add": ["3", "7"],
    "team-show": ["3"],
    "meeting-ingest": ["sample.txt"],
    "meeting-show": ["2"],
    "meeting-search": ["sample"],
    "meeting-item-close": ["7", "--json"],
    "meeting-prep": ["7"],
    "report-delivery": ["--evidence", "sample.json"],
    "report-custom": ["Summarize progress"],
    "plan-goal-create": ["Improve coverage"],
    "plan-goal-update": ["2", "--value", "5"],
    "plan-pip-create": ["7"],
    "plan-pip-show": ["7"],
    "plan-career": ["7"],
    "coach-analyze": ["7"],
    "coach-star": ["7", "--situation", "a", "--task", "b", "--action", "c", "--result", "d"],
    "coach-suggest": ["7"],
    "coach-investigate": ["1", "--why", "sample", "--verdict", "context"],
    "schedule-add": ["sample", "sync snapshot", "--weekdays"],
    "schedule-remove": ["sample"],
    "schedule-run": ["sample"],
    "schedule-enable": ["sample"],
    "schedule-disable": ["sample"],
}


def test_parser_commands_match_handlers():
    assert parser_commands().keys() == HANDLERS.keys() | {"tui"}


@contextmanager
def only_handler(command, monkeypatch):
    app = Mock()
    monkeypatch.setitem(sys.modules, "ascend.tui.app", SimpleNamespace(AscendApp=app))
    with ExitStack() as stack:
        handlers = {name: stack.enter_context(patch(path)) for name, path in HANDLERS.items()}
        handlers["tui"] = app
        yield handlers.pop(command)
        for other in handlers.values():
            other.assert_not_called()


@pytest.mark.parametrize("command", HANDLERS)
def test_command_handler(command, monkeypatch):
    argv = [command, *ARGUMENTS.get(command, [])]
    expected = cli._build_parser().parse_args(argv)
    with only_handler(command, monkeypatch) as handler:
        cli.main(argv)
    handler.assert_called_once_with(expected)


@pytest.mark.parametrize(
    "command, spelling, extra",
    [
        ("roster-list", "roster-list", ["--json"]),
        ("roster-list", "roster list", []),
        ("roster-list", "roster list", ["--json"]),
        ("team-list", "team list", []),
        ("meeting-list", "meeting list", []),
        ("meeting-item-close", "meeting item-close", ["7", "--json"]),
        ("plan-goal-create", "plan goal create", ["sample"]),
        ("plan-goal-create", "plan goal create", ["sample", "--team", "3"]),
    ] + [
        (name, name.replace("-", " "), [*ARGUMENTS.get(name, []), "--days", "17"])
        for name in DAYS
    ],
)
def test_command_spelling(command, spelling, extra, monkeypatch):
    expected = cli._build_parser().parse_args([command, *extra])
    with only_handler(command, monkeypatch) as handler:
        cli.main([*spelling.split(), *extra])
    handler.assert_called_once_with(expected)


def test_main_uses_sys_argv(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["ascend", "roster", "list"])
    expected = cli._build_parser().parse_args(["roster-list"])
    with only_handler("roster-list", monkeypatch) as handler:
        cli.main(None)
    handler.assert_called_once_with(expected)


def test_tui(monkeypatch):
    with only_handler("tui", monkeypatch) as app:
        cli.main(["tui"])
    app.assert_called_once_with()
    app.return_value.run.assert_called_once_with()

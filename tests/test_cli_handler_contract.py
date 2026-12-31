"""Compare the published CLI routes and entry-point results with offline dispatch."""

import json
import re
import runpy
import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import get_type_hints
from unittest.mock import Mock

import pytest

from ascend import cli
from ascend.commands import plan
from ascend.db import init_db


CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
CLI_CONTRACTS = [
    "src_ascend_cli",
    "contracts_src_ascend_cli_interface",
    "contracts_contracts_src_ascend_cli_interface_interface",
]


def _isolated_handlers(
    routes: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Mock]:
    """Expose only the published names to lazy imports, including the TUI."""
    handlers = {}
    for module, names in routes.items():
        stub = ModuleType(module)
        for name in names:
            path = f"{module}.{name}"
            handlers[path] = Mock(name=path)
            setattr(stub, name, handlers[path])
        monkeypatch.setitem(sys.modules, module, stub)
    return handlers


@pytest.mark.parametrize(
    "spelling, extra, target",
    [
        (
            "report delivery", ["--evidence", "comet.json"],
            "ascend.commands.delivery.cmd_report_delivery",
        ),
        (
            "report-analysis", ["--member", "17"],
            "ascend.commands.coach.cmd_report_analysis",
        ),
        (
            "coach outliers", ["--days", "21"],
            "ascend.commands.coach.cmd_coach_outliers",
        ),
        (
            "coach investigate", ["42", "--why", "trial import", "--verdict", "context"],
            "ascend.commands.coach.cmd_coach_investigate",
        ),
        (
            "coach audit", ["--since", "2031-04-08"],
            "ascend.commands.coach.cmd_coach_audit",
        ),
    ],
)
def test_published_dispatch(
    spelling: str, extra: list[str], target: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = CONTRACTS / "src_ascend_cli" / "interface.json"
    # Preserve repeated module keys as well as repeated names in a handler list.
    spec = json.loads(path.read_text(), object_pairs_hook=list)
    routes, = (value for key, value in spec if key == "dependency_contracts")
    command = spelling.replace(" ", "-")
    handler = "cmd_" + command.replace("-", "_")
    matches = [
        f"{module}.{name}"
        for module, names in routes
        for name in names
        if name == handler
    ]
    assert matches == [target]
    module, name = matches[0].rsplit(".", 1)
    assert callable(getattr(import_module(module), name))

    expected = cli._build_parser().parse_args([command, *extra])
    handlers = _isolated_handlers(dict(routes), monkeypatch)
    cli.main([*spelling.split(), *extra])
    handlers.pop(matches[0]).assert_called_once_with(expected)
    for other in handlers.values():
        other.assert_not_called()


@pytest.mark.parametrize("component", CLI_CONTRACTS)
def test_delivery_dependencies(component: str) -> None:
    directory = CONTRACTS / component
    spec = json.loads((directory / "interface.json").read_text())
    text = (directory / "interface.py").read_text()
    header, = re.findall(r"^#\s*Dependencies:\s*(.+)$", text, re.M)
    dependencies = [item.strip() for item in header.split(",")]
    assert sorted(dependencies) == sorted(spec["dependencies"])
    assert "ascend.commands.delivery" in dependencies


@pytest.mark.parametrize("component", CLI_CONTRACTS)
@pytest.mark.parametrize("filename", ["interface.json", "interface.py"])
def test_main_return_type(component: str, filename: str) -> None:
    path = CONTRACTS / component / filename
    if path.suffix == ".json":
        spec = json.loads(path.read_text())
        main, = (function for function in spec["functions"] if function["name"] == "main")
        output = "".join(main["output_type"].split()).removeprefix("typing.")
        assert output in {
            "int|None", "None|int", "Optional[int]", "Union[int,None]", "Union[None,int]",
        }
    else:
        entry = runpy.run_path(str(path))["main"]
        assert get_type_hints(entry)["return"] == int | None


@pytest.fixture
def goal_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "goals.db"
    monkeypatch.setattr(plan, "DB_PATH", path)
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path / "history")
    init_db(path).close()


def test_main_missing_goal(goal_store: None, capsys: pytest.CaptureFixture[str]) -> None:
    result = cli.main(["plan", "goal", "update", "73", "--value", "9"])
    assert type(result) is int
    assert result == 1
    assert json.loads(capsys.readouterr().out) == {"error": "goal #73 not found"}


def test_main_empty_goal_list(goal_store: None, capsys: pytest.CaptureFixture[str]) -> None:
    result = cli.main(["plan", "goal", "list", "--json"])
    assert result is None
    assert json.loads(capsys.readouterr().out) == []

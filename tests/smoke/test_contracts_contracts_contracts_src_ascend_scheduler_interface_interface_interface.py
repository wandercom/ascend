"""Check the published scheduler declarations without executing the stubs."""

import ast
from pathlib import Path

import pytest

STUB = (
    Path(__file__).resolve().parents[2]
    / "contracts"
    / "contracts_contracts_src_ascend_scheduler_interface_interface"
    / "interface.py"
)
MODULE = ast.parse(STUB.read_text(encoding="utf-8"), filename=str(STUB))
FUNCTIONS = {node.name: node for node in MODULE.body if isinstance(node, ast.FunctionDef)}


def test_required_functions():
    required = {
        "schedule_to_cron",
        "parse_cron",
        "_expand_field",
        "compute_next_run",
        "describe_cron",
        "_find_ascend_path",
        "_cron_to_calendar_intervals",
        "generate_plist",
        "write_plist",
        "load_plist",
        "unload_plist",
        "remove_plist",
    }
    missing = required - FUNCTIONS.keys()
    assert not missing


def test_cron_fields():
    cron_fields = next(
        node
        for node in MODULE.body
        if isinstance(node, ast.ClassDef) and node.name == "CronFields"
    )
    fields = {
        node.target.id: ast.unparse(node.annotation)
        for node in cron_fields.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    assert fields == {
        "minute": "str",
        "hour": "str",
        "dom": "str",
        "month": "str",
        "dow": "str",
    }


def test_schedule_to_cron_parameters():
    args = FUNCTIONS["schedule_to_cron"].args
    assert ast.unparse(args) == (
        "daily: bool=False, weekdays: bool=False, weekly: Optional[str]=None, "
        "biweekly: Optional[str]=None, monthly: Optional[str]=None, "
        "quarterly: bool=False, hour: int=9, minute: int=0"
    )


def test_compute_next_run_optional_after():
    args = FUNCTIONS["compute_next_run"].args
    assert ast.unparse(args) == "cron_expr: str, after: Optional[datetime]=None"


@pytest.mark.parametrize(
    "name, expected",
    [
        ("write_plist", "Optional[Path]"),
        ("load_plist", "bool"),
        ("unload_plist", "bool"),
    ],
)
def test_plist_return_type(name, expected):
    annotation = FUNCTIONS[name].returns
    assert annotation is not None
    assert ast.unparse(annotation) == expected

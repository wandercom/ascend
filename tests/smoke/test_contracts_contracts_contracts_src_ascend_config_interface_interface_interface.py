"""Check the published configuration declarations without executing the stubs."""

import ast
from pathlib import Path

import pytest

STUB = (
    Path(__file__).resolve().parents[2]
    / "contracts"
    / "contracts_contracts_src_ascend_config_interface_interface"
    / "interface.py"
)
MODULE = ast.parse(STUB.read_text(encoding="utf-8"), filename=str(STUB))
FUNCTIONS = {node.name: node for node in MODULE.body if isinstance(node, ast.FunctionDef)}


def test_default_lookback_hours_type():
    config = next(
        node
        for node in MODULE.body
        if isinstance(node, ast.ClassDef) and node.name == "AscendConfig"
    )
    fields = {
        node.target.id: ast.unparse(node.annotation)
        for node in config.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    assert fields["default_lookback_hours"] == "Optional[int]"


def test_load_config_optional_path():
    args = FUNCTIONS["load_config"].args
    assert ast.unparse(args) == "config_path: Optional[Path]=None"


def test_save_config_declared():
    assert "save_config" in FUNCTIONS


def test_set_config_value_parameters():
    args = FUNCTIONS["set_config_value"].args
    assert ast.unparse(args) == "key: str, value: str, config_path: Optional[Path]=None"


@pytest.mark.parametrize(
    "name, expected",
    [
        ("load_config", "AscendConfig"),
        ("get_config_value", "str"),
        ("set_config_value", "AscendConfig"),
    ],
)
def test_config_return_type(name, expected):
    annotation = FUNCTIONS[name].returns
    assert annotation is not None
    assert ast.unparse(annotation) == expected

"""Check the output interface against its published contract."""

import inspect
from typing import get_type_hints

import pytest

from contracts.contracts_src_ascend_output_interface import interface


def test_colorize_is_callable():
    assert callable(interface._colorize)


@pytest.mark.parametrize(
    ("function", "name", "default"),
    [
        (interface.print_report, "use_color", None),
        (interface.render_output, "json_mode", False),
        (interface.render_output, "copy", False),
    ],
)
def test_output_default(function, name, default):
    parameter = inspect.signature(function).parameters[name]
    assert parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert parameter.default is default


@pytest.mark.parametrize(
    ("function", "names"),
    [
        (interface.print_json, ["data"]),
        (interface.print_status, ["message"]),
        (interface.copy_to_clipboard, ["text"]),
        (interface.format_table, ["headers", "rows"]),
    ],
)
def test_required_parameters(function, names):
    parameters = inspect.signature(function).parameters
    assert list(parameters) == names
    for parameter in parameters.values():
        assert parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert parameter.default is inspect.Parameter.empty


def test_clipboard_return_type():
    assert get_type_hints(interface.copy_to_clipboard)["return"] is bool

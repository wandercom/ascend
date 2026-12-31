"""Check transcript declarations against the published interface."""

import inspect
import json
from pathlib import Path

import pytest

from contracts.src_ascend_transcript import interface


SPEC = json.loads(Path(interface.__file__).with_suffix(".json").read_text())


@pytest.mark.parametrize("spec", SPEC["types"], ids=lambda spec: spec["name"])
def test_record_fields(spec):
    record = vars(interface).get(spec["name"])
    assert inspect.isclass(record)
    assert record.__module__ == interface.__name__
    assert record.__name__ == spec["name"]
    assert inspect.get_annotations(record) == {
        field["name"]: field["type_ref"] for field in spec["fields"]
    }
    for field in spec["fields"]:
        if field["required"]:
            assert field["name"] not in vars(record)
        else:
            assert vars(record)[field["name"]] is None


@pytest.mark.parametrize("spec", SPEC["functions"], ids=lambda spec: spec["name"])
def test_function_signature(spec):
    function = vars(interface).get(spec["name"])
    assert inspect.isfunction(function)
    assert function.__module__ == interface.__name__
    assert function.__name__ == spec["name"]
    assert inspect.iscoroutinefunction(function) == spec["is_async"]

    signature = inspect.signature(function)
    assert list(signature.parameters) == [item["name"] for item in spec["inputs"]]
    for item in spec["inputs"]:
        parameter = signature.parameters[item["name"]]
        assert parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert parameter.annotation == item["type_ref"]
        assert (parameter.default is inspect.Parameter.empty) == item["required"]
    assert signature.return_annotation == spec["output_type"]

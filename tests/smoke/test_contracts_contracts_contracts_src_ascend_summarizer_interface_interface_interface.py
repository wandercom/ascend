"""Check the meeting summarizer declarations without calling the stubs."""

import inspect
import json
from pathlib import Path
from typing import get_type_hints

import pytest

from contracts.contracts_contracts_src_ascend_summarizer_interface_interface import interface


def test_input_limit():
    assert interface._MAX_INPUT_CHARS == 100_000


def test_meeting_item_kinds():
    members = interface.MeetingItemKind.__members__
    assert {name: item.value for name, item in members.items()} == {
        "action_item": "action_item",
        "decision": "decision",
        "topic": "topic",
        "concern": "concern",
        "win": "win",
    }


def test_meeting_item_fields():
    item = interface.MeetingItemExtract
    assert get_type_hints(item) == {
        "kind": interface.MeetingItemKind,
        "content": str,
        "owner": str | None,
    }
    assert "kind" not in vars(item)
    assert "content" not in vars(item)
    assert item.owner is None


@pytest.mark.parametrize(
    "name",
    ["summarize_transcript", "extract_items", "analyze_sentiment", "generate_prep"],
)
def test_processing_signature(name):
    contract = json.loads(Path(interface.__file__).with_suffix(".json").read_text())
    spec = next(f for f in contract["functions"] if f["name"] == name)
    signature = inspect.signature(getattr(interface, name))

    assert list(signature.parameters) == [item["name"] for item in spec["inputs"]]
    for item in spec["inputs"]:
        parameter = signature.parameters[item["name"]]
        assert parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert parameter.annotation == item["type_ref"]
        default = inspect.Parameter.empty if item["required"] else None
        assert parameter.default is default
    assert signature.return_annotation == spec["output_type"]

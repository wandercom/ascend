"""Contract tests for the meeting summarizer interface."""

from inspect import signature

import pytest

from contracts.contracts_src_ascend_summarizer_interface import interface


def test_input_limit():
    assert interface._MAX_INPUT_CHARS == 100_000


def test_meeting_item_kinds():
    kinds = interface.MeetingItemKind.__members__
    assert {name: kind.value for name, kind in kinds.items()} == {
        "action_item": "action_item",
        "decision": "decision",
        "topic": "topic",
        "concern": "concern",
        "win": "win",
    }


def test_owner_defaults_to_none():
    assert interface.MeetingItemExtract.owner is None


def test_get_client_accepts_config_keyword():
    signature(interface.get_client).bind(config=interface.AscendConfig())


@pytest.mark.parametrize(
    "operation",
    [interface.summarize_transcript, interface.extract_items, interface.analyze_sentiment],
)
def test_transcript_keywords_without_client(operation):
    signature(operation).bind(raw_text="Meeting notes", config=interface.AscendConfig())


def test_generate_prep_accepts_performance_data():
    prep = signature(interface.generate_prep)
    prep.bind("member", [], [], performance_data={}, config=None)
    assert prep.parameters["config"].default is None

"""Offline checks for meeting summaries and preparation requests."""

import json
from unittest.mock import Mock

import pytest

from ascend import summarizer
from ascend.audit import read_audit
from ascend.config import AscendConfig


@pytest.fixture(autouse=True)
def isolated_audit(tmp_path, monkeypatch):
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path)


def _client(reply):
    client = Mock()
    client.messages.create.return_value.content = [Mock(text=reply)]
    return client


def test_summary_returns_generated_text_and_logs_success():
    transcript = "Can we move the review to Friday? Yes, that works."
    summary = "The review moved to Friday."

    result = summarizer.summarize_transcript(transcript, AscendConfig(), _client(summary))

    assert result == summary
    assert [(entry["command"], entry["result"]) for entry in read_audit()] == [
        ("summarize_transcript", "success"),
    ]


def test_summary_request_truncates_at_sentence_boundary():
    sentence = "a" * 60_000 + "."
    transcript = sentence + " " + "b" * 50_000
    client = _client("Summary")

    summarizer.summarize_transcript(transcript, AscendConfig(), client)

    messages = client.messages.create.call_args.kwargs["messages"]
    assert messages[0]["content"] == sentence + " [TRUNCATED]"


def test_extract_keeps_items_and_owners_around_invalid_item():
    first = {"kind": "action_item", "content": "Draft outline", "owner": "editor"}
    invalid = {"kind": "topic", "content": "", "owner": None}
    last = {"kind": "action_item", "content": "Check figures", "owner": "reviewer"}
    client = _client(json.dumps([first, invalid, last]))

    items = summarizer.extract_items("Draft outline and check figures.", AscendConfig(), client)

    assert items == [first, last]


def test_sentiment_reads_json_score():
    client = _client('{"score": 0.625}')

    assert summarizer.analyze_sentiment("Good progress.", AscendConfig(), client) == 0.625


def test_sentiment_clamps_high_score():
    client = _client("1.25")

    assert summarizer.analyze_sentiment("Great progress.", AscendConfig(), client) == 1.0


def test_prep_request_includes_all_open_items():
    open_items = [
        {"content": "Review outline", "date": "2030-01-02"},
        {"content": "Confirm schedule", "date": "2030-01-03"},
    ]
    client = _client("Plan")

    summarizer.generate_prep("Member", [], open_items, config=AscendConfig(), client=client)

    content = client.messages.create.call_args.kwargs["messages"][0]["content"]
    assert "Review outline" in content
    assert "Confirm schedule" in content

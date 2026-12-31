"""Full meeting details on stdout and the clipboard through the meeting show CLI."""

import json
import re
from contextlib import closing
from pathlib import Path

import pytest

from ascend.db import get_connection
from tests.test_delivery_pip_output import clipboard as clipboard
from tests.test_meeting import meeting_db as meeting_db
from tests.test_meeting_model import invoke

TRANSCRIPT_41 = "A" * 2000 + "FINAL"
TRANSCRIPT_42 = "Review the map".rjust(4000, "B")
TRANSCRIPT_43 = "Speaker: Follow the blue trail.\n" * 80


@pytest.fixture(autouse=True)
def stored_meetings(meeting_db: Path) -> None:
    with closing(get_connection(meeting_db)) as conn, conn:
        conn.executemany(
            "INSERT INTO meetings (id, member_id, date, raw_text, summary) "
            "VALUES (?, 7, ?, ?, ?)",
            [
                (41, "2030-01-01", TRANSCRIPT_41, None),
                (42, "2030-01-02", TRANSCRIPT_42, None),
                (43, "2030-01-03", TRANSCRIPT_43, "Route agreed"),
                (44, "2030-01-04", None, None),
            ],
        )
        conn.executemany(
            "INSERT INTO meeting_items (meeting_id, kind, content) VALUES (?, ?, ?)",
            [
                (43, "action_item", "Print the guide"),
                (43, "decision", "Take the blue trail"),
                (44, "decision", "Meet at the bridge"),
            ],
        )


def _show(meeting_id: int, *options: str) -> str:
    code, out, err = invoke("show", str(meeting_id), *options)
    assert code == 0, err
    return out.removesuffix("\n")


def test_show_prints_entire_transcript(clipboard: list[str]) -> None:
    output = _show(41)
    assert TRANSCRIPT_41 in output
    assert clipboard == []


def test_show_copies_entire_text(clipboard: list[str]) -> None:
    output = _show(42, "--copy")
    assert clipboard == [output]
    assert "Meeting 42" in output
    assert TRANSCRIPT_42 in output


def test_show_copies_json_with_summary_and_items(clipboard: list[str]) -> None:
    original = json.loads(_show(43, "--json"))
    assert clipboard == []

    output = _show(43, "--json", "--copy")
    shown = json.loads(output)
    assert shown == original
    assert shown["id"] == 43
    assert shown["raw_text"] == TRANSCRIPT_43
    assert shown["summary"] == "Route agreed"
    assert [(item["kind"], item["content"]) for item in shown["items"]] == [
        ("action_item", "Print the guide"),
        ("decision", "Take the blue trail"),
    ]
    assert clipboard == [output]


def test_show_copies_json_without_transcript(clipboard: list[str]) -> None:
    output = _show(44, "--json", "--copy")
    shown = json.loads(output)
    assert shown["id"] == 44
    assert shown["raw_text"] is None
    decision, = shown["items"]
    assert decision["kind"] == "decision"
    assert decision["content"] == "Meet at the bridge"
    assert clipboard == [output]


def test_show_missing_meeting_json(clipboard: list[str]) -> None:
    _, out, err = invoke("show", "905", "--json")
    assert not err
    result = json.loads(out)
    assert isinstance(result, dict)
    assert isinstance(result.get("error"), str)
    assert re.search(r"\b905\b", result["error"])
    assert clipboard == []

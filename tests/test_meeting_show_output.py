"""Full meeting details on stdout and the clipboard through the meeting show CLI."""

import json
import os
import re
import subprocess
import sys
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.cli import main
from ascend.db import get_connection
from ascend.transcript import MAX_RAW_TEXT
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


@pytest.mark.parametrize("restricted_path", [False, True], ids=["default-path", "no-head"])
@pytest.mark.parametrize("options", [(), ("--json",)], ids=["text", "json"])
def test_show_copies_full_output_when_head_exits(
    meeting_db: Path, clipboard: list[str], options: tuple[str, ...],
    restricted_path: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if restricted_path:
        monkeypatch.setenv("PATH", str(tmp_path))

    transcript = "Review the map".rjust(MAX_RAW_TEXT, "山")
    with closing(get_connection(meeting_db)) as conn, conn:
        conn.execute("UPDATE meetings SET raw_text = ? WHERE id = 43", (transcript,))

    expected = _show(43, *options)
    if options:
        assert json.loads(expected)["raw_text"] == transcript
    else:
        assert expected.endswith(transcript)
    assert clipboard == []

    # Read one line and exit like head -n1, without relying on a system utility.
    read_first_line = "import sys\nsys.stdout.buffer.write(sys.stdin.buffer.readline())"
    with subprocess.Popen(
        [sys.executable, "-B", "-I", "-S", "-c", read_first_line],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8",
    ) as head:
        assert head.stdin is not None
        with redirect_stdout(head.stdin):
            assert main(["meeting", "show", "43", *options, "--copy"]) in (None, 0)
        first_line, _ = head.communicate()
        assert head.returncode == 0
    assert first_line == expected.partition("\n")[0] + "\n"
    assert clipboard == [expected]


def test_show_broken_pipe_without_copy(clipboard: list[str]) -> None:
    code, _, err = invoke("show", "42", interrupt=True)
    assert code == 0
    assert not err
    assert clipboard == []


def test_show_buffered_pipe_failure_copies_only_once(clipboard: list[str]) -> None:
    expected = _show(42)
    next_meeting = _show(44)
    reader, writer = os.pipe()
    os.close(reader)
    # The report fits in the buffer. Only flushing it reveals the closed reader.
    with os.fdopen(writer, "w", encoding="utf-8") as pipe:
        with patch("sys.__stdout__", pipe), redirect_stdout(pipe):
            assert main(["meeting", "show", "42", "--copy"]) in (None, 0)
            assert clipboard == [expected]
            assert main(["meeting", "show", "44", "--copy"]) in (None, 0)
    assert clipboard == [expected, next_meeting]


@pytest.mark.parametrize("options", [(), ("--json",)], ids=["text", "json"])
def test_show_copies_without_stdout(clipboard: list[str], options: tuple[str, ...]) -> None:
    expected = _show(43, *options)
    with patch("sys.__stdout__", None), redirect_stdout(None):
        assert main(["meeting", "show", "43", *options, "--copy"]) in (None, 0)
    assert clipboard == [expected]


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


@pytest.mark.parametrize("meeting_id", [-(2**63) - 1, 2**63])
def test_show_out_of_range_id_json(meeting_id: int, clipboard: list[str]) -> None:
    output = _show(meeting_id, "--json")
    assert json.loads(output) == {"error": f"Error: meeting {meeting_id} not found"}
    assert clipboard == []


@pytest.mark.parametrize("meeting_id", [-(2**63), 2**63 - 1])
def test_show_sqlite_id_limits(
    meeting_db: Path, meeting_id: int, clipboard: list[str],
) -> None:
    with closing(get_connection(meeting_db)) as conn, conn:
        conn.execute(
            "INSERT INTO meetings (id, member_id, date) VALUES (?, 7, '2030-01-05')",
            (meeting_id,),
        )
    assert json.loads(_show(meeting_id, "--json"))["id"] == meeting_id
    assert clipboard == []

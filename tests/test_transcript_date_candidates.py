"""Calendar date selection in transcript parsing and offline meeting imports."""

import os
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from ascend.db import get_connection
from ascend.transcript import check_duplicate, detect_date, parse_transcript
from tests.test_meeting import meeting_db as meeting_db
from tests.test_meeting_folder_model import Model, Note, _command, _folder_snapshot, model as model


@pytest.mark.parametrize(("filename", "member_name"), [
    ("planning_2032-02-29.md", None),
    ("planning_2032-02-29_Mira_Vale.md", None),
    ("2032-02-29_Mira_Vale.md", "Mira Vale"),
])
def test_parse_leap_day_preserves_member_and_speaker(
    tmp_path: Path, filename: str, member_name: str | None,
) -> None:
    path = tmp_path / filename
    path.write_text("Mira: Ready", encoding="utf-8")

    parsed = parse_transcript(path)

    assert parsed.date == "2032-02-29"
    assert parsed.member_name == member_name
    assert [(turn.speaker, turn.text) for turn in parsed.turns] == [("Mira", "Ready")]


def test_embedded_filename_date_precedes_content() -> None:
    assert detect_date("notes_2031-05-06.txt", "Meeting 2031-05-09") == "2031-05-06"


def test_impossible_filename_date_does_not_hide_correction() -> None:
    assert detect_date("2031-02-30_corrected_2031-02-28.txt", "Draft") == "2031-02-28"


@pytest.mark.parametrize(("filename", "content", "expected"), [
    ("2031-13-2032-02-29.txt", "Draft", "2032-02-29"),
    ("notes.txt", "2031-13-2032-02-29", "2032-02-29"),
    ("2031-12-2032-02-29.txt", "Draft", "2031-12-20"),
], ids=["invalid-prefix", "in-content", "valid-prefix"])
def test_first_valid_overlapping_date(filename: str, content: str, expected: str) -> None:
    assert detect_date(filename, content) == expected


def test_first_valid_filename_date_wins_in_reading_order() -> None:
    filename = "review_2031-12-07_2031-01-02.md"
    assert detect_date(filename, "Meeting 2031-03-01") == "2031-12-07"


def test_exhausts_filename_candidates_before_reading_content() -> None:
    filename = "draft-2031-02-29.2031-04-31.2031-03-06-final.md"
    assert detect_date(filename, "Meeting 2031-03-01") == "2031-03-06"


def test_first_valid_date_on_line_precedes_later_dates_and_lines() -> None:
    content = "Invalid 2031-13-01, meeting 2031-03-04, follow-up 2031-03-08\n2031-01-01"
    assert detect_date("notes.txt", content) == "2031-03-04"


def test_first_content_date_wins_over_earliest_calendar_date() -> None:
    content = "Meeting 2031-12-07, previous meeting 2031-01-02"
    assert detect_date("notes.txt", content) == "2031-12-07"


def test_invalid_filename_dates_fall_back_to_later_content_candidates() -> None:
    filename = "2031-02-29_draft_2031-04-31.md"
    content = "Invalid 2031-13-01\nDraft 2031-02-30, 2031-04-31, corrected to 2031-05-02"
    assert detect_date(filename, content) == "2031-05-02"


def test_correction_on_twentieth_line_is_included() -> None:
    content = "\n" * 19 + "2031-04-31 corrected to 2031-04-30\n2031-05-01"
    assert detect_date("minutes.md", content) == "2031-04-30"


def test_blank_lines_count_toward_twenty_line_limit(tmp_path: Path) -> None:
    path = tmp_path / "minutes.md"
    path.write_text("\n" * 20 + "2031-05-01", encoding="utf-8")
    assert parse_transcript(path).date is None


def test_only_impossible_dates_return_none() -> None:
    assert detect_date("2031-02-29.txt", "Draft 2031-04-31, revised 2031-13-01") is None


@pytest.mark.parametrize(("filename", "content"), [
    ("notes_20310506.txt", "Draft"),
    ("notes.txt", "Meeting 2031-5-6"),
])
def test_dates_require_dashes_and_zero_padding(filename: str, content: str) -> None:
    assert detect_date(filename, content) is None


def test_date_beyond_truncated_text_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    prefix = "x" * 100_000
    path.write_text(prefix + "\n2031-05-06", encoding="utf-8")

    parsed = parse_transcript(path)

    assert parsed.raw_text == prefix
    assert parsed.date is None


@pytest.fixture
def dated_transcript(tmp_path: Path, meeting_db: Path) -> Path:
    with closing(get_connection(meeting_db)) as conn, conn:
        conn.execute("INSERT INTO members (id, name) VALUES (17, 'Mira')")
    path = tmp_path / "notes_2031-05-06.txt"
    path.write_text("Mira: Meeting 2031-05-09", encoding="utf-8")
    return path


def test_reimport_skips_same_filename_member_and_date(
    meeting_db: Path, dated_transcript: Path,
) -> None:
    args = ("ingest", str(dated_transcript), "--member", "17", "--no-llm")
    first = _command(*args)
    with closing(get_connection(meeting_db)) as conn:
        assert check_duplicate(dated_transcript.name, 17, "2031-05-06", conn)
        assert not check_duplicate(dated_transcript.name, 17, "2031-05-09", conn)
    second = _command(*args)

    assert first["skipped"] == []
    entry, = first["ingested"]
    assert second["ingested"] == []
    assert second["skipped"] == [{"file": dated_transcript.name, "reason": "already ingested"}]
    with closing(get_connection(meeting_db)) as conn:
        row, = conn.execute("SELECT id, source_file, member_id, date FROM meetings")
    assert tuple(row) == (entry["meeting_id"], dated_transcript.name, 17, "2031-05-06")
    assert entry["date"] == "2031-05-06"


@pytest.mark.parametrize(("source_file", "member_id", "date"), [
    ("notes_2031-05-06.txt", 17, "2031-05-09"),
    ("notes_2031-05-06.txt", 7, "2031-05-06"),
    ("other_2031-05-06.txt", 17, "2031-05-06"),
], ids=["different-date", "different-member", "different-file"])
def test_distinct_meeting_key_leaves_historical_row_untouched(
    meeting_db: Path, dated_transcript: Path, source_file: str, member_id: int, date: str,
) -> None:
    with closing(get_connection(meeting_db)) as conn:
        with conn:
            conn.execute(
                "INSERT INTO meetings (source_file, member_id, date, raw_text, created_at) "
                "VALUES (?, ?, ?, ?, '2031-05-09 12:00:00')",
                (source_file, member_id, date, dated_transcript.read_text(encoding="utf-8")),
            )
        previous = _folder_snapshot(conn)["meetings"]
        historical, = previous.values()
        assert historical["date"] == date
        assert "created_at" not in historical
        report = _command("ingest", str(dated_transcript), "--member", "17", "--no-llm")
        stored = _folder_snapshot(conn)["meetings"]

    assert report["skipped"] == []
    entry, = report["ingested"]
    corrected = stored.pop(entry["meeting_id"])
    assert stored == previous
    assert (corrected["source_file"], corrected["member_id"], corrected["date"]) == (
        dated_transcript.name, 17, "2031-05-06",
    )


def test_duplicate_at_write_uses_embedded_filename_date(model: Model) -> None:
    note = Note("notes_2031-05-06.txt", "2031-05-06", "Mint: Meeting 2031-05-09")
    model.overlap(note, at_write=True)


@pytest.mark.parametrize(("content", "expected"), [
    ("Mira: Draft 2031-04-31", "2031-05-12"),
    ("Mira: Draft 2031-04-31 corrected to 2031-04-30", "2031-04-30"),
], ids=["invalid-only", "corrected-content"])
def test_ingest_uses_file_modification_date_only_when_no_date_qualifies(
    meeting_db: Path, tmp_path: Path, content: str, expected: str,
) -> None:
    path = tmp_path / "notes_2031-02-29.txt"
    path.write_text(content, encoding="utf-8")
    stamp = datetime(2031, 5, 12, 12).timestamp()
    os.utime(path, (stamp, stamp))

    _command("ingest", str(path), "--member", "7", "--no-llm")

    with closing(get_connection(meeting_db)) as conn:
        row, = conn.execute("SELECT date FROM meetings")
    assert row["date"] == expected

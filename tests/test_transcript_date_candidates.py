"""Meeting dates in transcript filenames and the first 20 lines of content."""

from pathlib import Path

from ascend.transcript import detect_date, parse_transcript


def test_leap_day_inside_markdown_filename() -> None:
    assert detect_date("planning_2032-02-29.md", "Planning notes") == "2032-02-29"


def test_embedded_filename_date_takes_priority_over_content() -> None:
    assert detect_date("notes_2031-05-06.txt", "Meeting 2031-05-09") == "2031-05-06"


def test_invalid_filename_date_does_not_hide_correction() -> None:
    filename = "2031-02-30_corrected_2031-02-28.txt"
    assert detect_date(filename, "Meeting notes") == "2031-02-28"


def test_invalid_month_does_not_hide_date_on_same_line() -> None:
    content = "Invalid 2031-13-01, meeting 2031-03-04"
    assert detect_date("notes.txt", content) == "2031-03-04"


def test_correction_on_line_20_is_included() -> None:
    content = "Notes\n" * 19 + "2031-04-31 corrected to 2031-04-30\n2031-05-01"
    assert detect_date("notes.txt", content) == "2031-04-30"


def test_date_on_line_21_is_ignored_even_after_a_blank_line() -> None:
    content = "Notes\n" * 19 + "\n2031-05-01"
    assert detect_date("notes.txt", content) is None


def test_first_valid_filename_date_wins_in_reading_order() -> None:
    filename = "draft_2031-02-29_2031-04-31_2031-05-06_to_2031-05-13_was_2031-05-02.md"
    assert detect_date(filename, "Meeting 2031-05-09") == "2031-05-06"


def test_filename_date_can_be_surrounded_by_punctuation() -> None:
    filename = "Planning (2031-06-12) revised 2031-06-19.md"
    assert detect_date(filename, "Planning notes") == "2031-06-12"


def test_first_valid_date_on_a_line_wins_in_reading_order() -> None:
    content = (
        "Invalid 2031-02-29 and 2031-04-31, meeting 2031-05-06, previously 2031-05-02\n"
        "Next meeting 2031-05-13"
    )
    assert detect_date("notes.txt", content) == "2031-05-06"


def test_invalid_filename_and_first_line_fall_back_to_next_valid_line() -> None:
    content = "Invalid 2031-04-31\nMeeting 2031-05-06\nFollow-up 2031-05-09"
    assert detect_date("2031-02-29_notes.txt", content) == "2031-05-06"


def test_only_invalid_dates_return_none() -> None:
    assert detect_date("2031-02-29.txt", "2031-13-01 or 2031-04-31") is None


def test_embedded_date_does_not_introduce_a_member_name(tmp_path: Path) -> None:
    path = tmp_path / "notes_2031-05-06_Avery_Reed.txt"
    path.write_text("Meeting notes", encoding="utf-8")

    parsed = parse_transcript(path)
    assert parsed.date == "2031-05-06"
    assert parsed.member_name is None


def test_invalid_leading_date_preserves_member_name(tmp_path: Path) -> None:
    path = tmp_path / "2031-02-29_Avery_Reed.md"
    path.write_text("Meeting 2031-02-28", encoding="utf-8")

    parsed = parse_transcript(path)
    assert parsed.date == "2031-02-28"
    assert parsed.member_name == "Avery Reed"

"""Check that milestone updates preserve the goal listing's columns."""

import random

import pytest

from ascend.output import format_table


def decode_row(line: str) -> list[str]:
    assert line.startswith("|") and line.endswith("|")
    cells = []
    cell = []
    chars = iter(line[1:-1])
    for char in chars:
        if char == "\\":
            cell.append(next(chars))
        elif char == "|":
            cells.append("".join(cell).strip())
            cell = []
        else:
            cell.append(char)
    cells.append("".join(cell).strip())
    return cells


@pytest.mark.parametrize("seed", range(10))
def test_schedule_table(seed):
    rng = random.Random(seed)
    headers = ["ID", "Type", "Member", "Title", "Progress", "Status"]
    rows = [
        [str(i), "career", f"Member {seed}", f"Saturn {name} 2030-09-12", "", "active"]
        for i, name in enumerate(("rings", "globe"), start=1)
    ]

    def check_listing():
        expected = [row.copy() for row in rows]
        table = format_table(headers, rows)
        assert table == format_table(headers, rows)
        assert rows == expected
        header, separator, *data = table.splitlines()
        assert decode_row(header) == headers
        assert len(decode_row(separator)) == len(headers)
        assert [decode_row(line) for line in data] == expected

    check_listing()
    completed = rng.randrange(2)
    rows[completed][4:] = ["10/10 (100%)", "completed"]
    progress = rng.randrange(1, 10)
    rows[1 - completed][4] = f"{progress}/10 ({progress * 10}%)"
    check_listing()
    rows[0][3] = "Saturn rings | 2030-09-13"
    check_listing()
    for count in (1, 2, 3):
        rows[0][3] = "Saturn rings " + "\\" * count + "| 2030-09-13"
        check_listing()

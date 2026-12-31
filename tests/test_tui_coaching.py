"""Risk rankings and member details on the coaching screen."""

from __future__ import annotations

import json
from contextlib import closing

import pytest
from textual.app import App, ComposeResult
from textual.widgets import DataTable, Markdown

from ascend.commands import coach
from ascend.db import init_db
from ascend.tui.screens.coaching import CoachingPanel


class CoachingApp(App):
    def compose(self) -> ComposeResult:
        yield CoachingPanel()


@pytest.fixture
def coaching_db(tmp_path, monkeypatch):
    db_path = tmp_path / "ascend.db"
    monkeypatch.setattr("ascend.config.DB_PATH", db_path)

    def risks(member, conn):
        score, signals = {
            1: (25, ["High workload", "Open actions"]),
            2: (50, ["Low sentiment", "Declining activity", "Sole contributor"]),
            3: (75, ["Inactive signal"]),
        }[member["id"]]
        return {
            "member_id": member["id"],
            "member": member["name"],
            "risk_score": score,
            "signals": signals,
            "details": {},
        }

    monkeypatch.setattr(coach, "_compute_risks", risks)
    with closing(init_db(db_path)) as conn:
        conn.executemany(
            "INSERT INTO members (id, name, status) VALUES (?, ?, ?)",
            [(1, "Member A", "active"), (2, "Member B", "active"), (3, "Member C", "inactive")],
        )
        conn.commit()
        yield conn


@pytest.mark.asyncio
async def test_active_risk_rankings(coaching_db):
    app = CoachingApp()
    async with app.run_test():
        table = app.query_one(DataTable)
        assert [table.get_row_at(i) for i in range(table.row_count)] == [
            ["Member B", "50", "3", "High Risk"],
            ["Member A", "25", "2", "Medium"],
        ]


@pytest.mark.asyncio
async def test_highlight_changes_risk_details(coaching_db):
    app = CoachingApp()
    async with app.run_test() as pilot:
        table = app.query_one(DataTable)
        detail = app.query_one(Markdown)

        table.move_cursor(row=1)
        await pilot.pause()
        assert "Member A" in detail.source
        assert "25/100" in detail.source
        assert "High workload" in detail.source
        assert "Open actions" in detail.source
        assert "Low sentiment" not in detail.source

        table.move_cursor(row=0)
        await pilot.pause()
        assert "Member B" in detail.source
        assert "50/100" in detail.source
        assert "Low sentiment" in detail.source
        assert "Declining activity" in detail.source
        assert "Sole contributor" in detail.source
        assert "Member A" not in detail.source
        assert "High workload" not in detail.source


@pytest.mark.asyncio
async def test_recent_coaching_entries(coaching_db):
    preview = "x" * 199 + "Z"
    coaching_db.executemany(
        """INSERT INTO coaching_entries (member_id, kind, content, created_at)
           VALUES (?, 'observation', ?, ?)""",
        [
            (1, preview + "overflow", "2026-01-06"),
            (1, "Oldest", "2026-01-01"),
            (1, "Second", "2026-01-02"),
            (1, "Third", "2026-01-03"),
            (1, "Fourth", "2026-01-04"),
            (1, "Fifth", "2026-01-05"),
            (2, "Other member", "2026-01-07"),
        ],
    )
    coaching_db.commit()

    app = CoachingApp()
    async with app.run_test() as pilot:
        app.query_one(DataTable).move_cursor(row=1)
        await pilot.pause()
        detail = app.query_one(Markdown).source
        assert "Other member" not in detail
        assert "Oldest" not in detail
        entries = [line[2:] for line in detail.splitlines() if line.startswith("> ")]
        assert entries == [preview, "Fifth", "Fourth", "Third", "Second"]


@pytest.mark.asyncio
async def test_recent_star_results(coaching_db):
    for day in (2, 4, 1, 3):
        assessment = {
            "situation": "Repeated work",
            "task": "Reduce repetition",
            "action": "Automated a step",
            "result": f"Steps saved: {day}",
        }
        coaching_db.execute(
            """INSERT INTO coaching_entries (member_id, kind, content, created_at)
               VALUES (1, 'star_assessment', ?, ?)""",
            (json.dumps(assessment), f"2026-02-0{day}"),
        )
    coaching_db.commit()

    app = CoachingApp()
    async with app.run_test() as pilot:
        app.query_one(DataTable).move_cursor(row=1)
        await pilot.pause()
        detail = app.query_one(Markdown).source
        # The general history also includes the raw assessment JSON.
        _, heading, assessments = detail.partition("### STAR Assessments")
        assert heading
        results = [line for line in assessments.splitlines() if "**Result:**" in line]
        assert results == [
            "- **Result:** Steps saved: 4",
            "- **Result:** Steps saved: 3",
            "- **Result:** Steps saved: 2",
        ]

"""Roster filtering, command palette selection and member details in the terminal UI."""

from __future__ import annotations

from contextlib import asynccontextmanager, closing

import pytest
from textual.widgets import ContentSwitcher, DataTable, Input, Static

from ascend import config
from ascend.db import init_db
from ascend.tui.app import AscendApp


@pytest.fixture
def roster_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ASCEND_HOME", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "ascend.db")
    with closing(init_db(config.DB_PATH)) as conn:
        yield conn


@asynccontextmanager
async def roster_screen(conn, *names):
    conn.executemany("INSERT INTO members (name) VALUES (?)", [(name,) for name in names])
    conn.commit()
    app = AscendApp()
    async with app.run_test(size=(120, 50)) as pilot:
        await pilot.press("2")
        assert app.query_one("#content", ContentSwitcher).current == "roster"
        table = app.query_one("#roster-table", DataTable)
        search = app.query_one("#roster-filter", Input)
        yield pilot, table, search


def _names(table):
    return [table.get_row_at(i)[0] for i in range(table.row_count)]


async def _choose_member(pilot, name):
    screen = pilot.app.screen
    await pilot.press("ctrl+p")
    assert pilot.app.screen is not screen
    pilot.app.screen.query_one(Input).value = name
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.press("enter")
    await pilot.pause()
    assert pilot.app.screen is screen
    assert pilot.app.query_one("#content", ContentSwitcher).current == "roster"


def _assert_selected(pilot, table, name):
    assert table.display and table.visible and table.show_cursor
    assert table.cursor_type == "row"
    assert table.get_row_at(table.cursor_row)[0] == name
    card_name = pilot.app.query_one("#card-name", Static)
    assert card_name.display and card_name.visible
    assert str(card_name.render()) == name
    assert not pilot.app.query_one("#card-placeholder").display


@pytest.mark.asyncio
async def test_palette_reveals_member_hidden_by_filter(roster_db):
    async with roster_screen(roster_db, "Kes", "Viri", "Jora") as (pilot, table, search):
        search.value = "Jora"
        await pilot.pause()
        assert search.value == "Jora"
        assert _names(table) == ["Jora"]

        await _choose_member(pilot, "Kes")
        assert search.value == ""
        assert _names(table) == ["Jora", "Kes", "Viri"]
        _assert_selected(pilot, table, "Kes")


@pytest.mark.asyncio
async def test_palette_selects_member_from_empty_results(roster_db):
    async with roster_screen(roster_db, "Deni", "Aro") as (pilot, table, search):
        search.value = "zzz"
        await pilot.pause()
        assert search.value == "zzz"
        assert table.row_count == 0

        await _choose_member(pilot, "Deni")
        assert search.value == ""
        assert _names(table) == ["Aro", "Deni"]
        _assert_selected(pilot, table, "Deni")


@pytest.mark.asyncio
async def test_palette_finds_member_added_after_mount(roster_db):
    async with roster_screen(roster_db, "Viri", "Jora") as (pilot, table, _):
        assert _names(table) == ["Jora", "Viri"]
        with roster_db:
            roster_db.execute("INSERT INTO members (name, status) VALUES ('Nola', 'active')")

        await _choose_member(pilot, "Nola")
        assert _names(table) == ["Jora", "Nola", "Viri"]
        _assert_selected(pilot, table, "Nola")


@pytest.mark.asyncio
async def test_palette_selects_by_id_when_names_match(roster_db):
    roster_db.executemany(
        "INSERT INTO members (id, name, title) VALUES (?, 'Kes', ?)",
        [(12, "Designer"), (34, "Engineer")],
    )
    async with roster_screen(roster_db, "Jora") as (pilot, table, search):
        search.value = "Jora"
        await pilot.pause()
        assert _names(table) == ["Jora"]

        # Both palette entries read "Kes". Invoke the chosen entry's action by ID.
        pilot.app.action_show_member(34)
        await pilot.pause()
        _assert_selected(pilot, table, "Kes")
        assert table.get_row_at(table.cursor_row)[2] == "Engineer"
        title = pilot.app.query_one("#card-title", Static)
        assert title.display and "Engineer" in str(title.render())


@pytest.mark.asyncio
async def test_empty_filter_results_replace_member_details_with_placeholder(roster_db):
    async with roster_screen(roster_db, "Aro", "Viri") as (pilot, table, search):
        table.focus()
        await pilot.press("down")
        _assert_selected(pilot, table, "Viri")

        search.value = "zzz"
        await pilot.pause()
        assert search.value == "zzz"
        assert table.row_count == 0
        placeholder = pilot.app.query_one("#card-placeholder", Static)
        assert placeholder.display and placeholder.visible
        assert "Select a member to view details" in str(placeholder.render())
        assert not pilot.app.query_one("#card-name").display
        assert not pilot.app.query_one("#card-status").display


@pytest.mark.asyncio
async def test_refresh_preserves_roster_filter(roster_db):
    async with roster_screen(roster_db, "Aro", "Beli") as (pilot, table, search):
        search.value = "Aro"
        await pilot.pause()
        assert _names(table) == ["Aro"]

        # A changed title distinguishes a filtered refresh from a no-op.
        with roster_db:
            roster_db.execute("UPDATE members SET title = 'Designer' WHERE name = 'Aro'")
        table.focus()
        await pilot.press("r")
        await pilot.pause()
        assert search.value == "Aro"
        assert _names(table) == ["Aro"]
        assert table.get_row_at(0)[2] == "Designer"

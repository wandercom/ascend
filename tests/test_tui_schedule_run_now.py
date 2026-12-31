"""Run saved commands from the terminal schedule manager."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from textual.widgets import DataTable

from ascend.db import init_db
from ascend.tui.app import AscendApp
from tests.test_schedule import isolated_home as isolated_home

NEXT_RUN = "2026-02-20 09:00"


@pytest.fixture
def schedule_db(isolated_home: Path) -> Iterator[sqlite3.Connection]:
    with closing(init_db(isolated_home / "ascend.db")) as conn:
        yield conn


def _add_schedule(conn: sqlite3.Connection, name: str, command: str) -> None:
    with conn:
        conn.execute(
            """INSERT INTO schedules (name, command, cron_expr, next_run)
               VALUES (?, ?, '0 9 * * *', ?)""",
            (name, command, NEXT_RUN),
        )


@asynccontextmanager
async def _schedule_screen():
    app = AscendApp()
    with patch("ascend.cli.main", autospec=True, return_value=None) as runner:
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.press("6")
            app.query_one("#schedules-table", DataTable).focus()
            with patch.object(app, "notify", wraps=app.notify) as notify:
                yield pilot, runner, notify


def _assert_notice(notify: Mock, severity: str, name: str | None = None) -> None:
    notify.assert_called_once()
    args, kwargs = notify.call_args
    assert kwargs.get("severity", "information") == severity
    message = args[0] if args else kwargs["message"]
    assert message
    if name is not None:
        assert name in message or name in kwargs.get("title", "")
    if severity == "error":
        assert not re.fullmatch(r"Schedule '.+' executed", message)


@pytest.mark.asyncio
async def test_run_now_strips_program_name(schedule_db: sqlite3.Connection) -> None:
    _add_schedule(schedule_db, "settings", "ascend config show --json")

    async with _schedule_screen() as (pilot, runner, notify):
        assert await pilot.click("#btn-run")
        runner.assert_called_once_with(["config", "show", "--json"])
        _assert_notice(notify, "information", "settings")

    row = schedule_db.execute("SELECT last_run FROM schedules").fetchone()
    assert row["last_run"]


@pytest.mark.asyncio
async def test_run_now_strips_only_one_program_name(schedule_db: sqlite3.Connection) -> None:
    _add_schedule(schedule_db, "double-prefix", "ascend ascend config show")

    async with _schedule_screen() as (pilot, runner, notify):
        runner.side_effect = SystemExit(2)
        await pilot.press("space")
        runner.assert_called_once_with(["ascend", "config", "show"])
        _assert_notice(notify, "error")


@pytest.mark.asyncio
async def test_space_preserves_quoted_member(schedule_db: sqlite3.Connection) -> None:
    _add_schedule(schedule_db, "member-report", "ascend report performance --member 'Neri Vale'")

    async with _schedule_screen() as (pilot, runner, notify):
        await pilot.press("space")
        runner.assert_called_once_with(["report", "performance", "--member", "Neri Vale"])
        _assert_notice(notify, "information", "member-report")


@pytest.mark.asyncio
async def test_run_now_reports_nonzero_return(schedule_db: sqlite3.Connection) -> None:
    _add_schedule(schedule_db, "goal-update", "plan goal update 404 --value 3")

    async with _schedule_screen() as (pilot, runner, notify):
        runner.return_value = 1
        assert await pilot.click("#btn-run")
        runner.assert_called_once_with(["plan", "goal", "update", "404", "--value", "3"])
        _assert_notice(notify, "error", "goal-update")


@pytest.mark.asyncio
async def test_run_now_recovers_from_unsuccessful_exit(schedule_db: sqlite3.Connection) -> None:
    _add_schedule(schedule_db, "daily-sync", "sync --hours 0")
    _add_schedule(schedule_db, "team-report", "report team --team ascend")

    async with _schedule_screen() as (pilot, runner, notify):
        runner.side_effect = [SystemExit(2), None]
        await pilot.press("space")
        runner.assert_called_once_with(["sync", "--hours", "0"])
        _assert_notice(notify, "error")

        # Run a second row on the same screen. Here "ascend" is the team name.
        notify.reset_mock()
        await pilot.press("down", "space")
        runner.assert_called_with(["report", "team", "--team", "ascend"])
        assert runner.call_count == 2
        _assert_notice(notify, "information", "team-report")


@pytest.mark.asyncio
async def test_run_now_accepts_successful_exit(schedule_db: sqlite3.Connection) -> None:
    _add_schedule(schedule_db, "version", "ascend --version")

    async with _schedule_screen() as (pilot, runner, notify):
        runner.side_effect = SystemExit(0)
        await pilot.press("space")
        runner.assert_called_once_with(["--version"])
        _assert_notice(notify, "information", "version")


@pytest.mark.asyncio
async def test_run_now_rejects_unmatched_quote(schedule_db: sqlite3.Connection) -> None:
    _add_schedule(schedule_db, "fern-report", "report team --team 'Fern")

    async with _schedule_screen() as (pilot, runner, notify):
        await pilot.press("space")
        runner.assert_not_called()
        _assert_notice(notify, "error")

    row = schedule_db.execute("SELECT last_run, next_run FROM schedules").fetchone()
    assert row["last_run"] is None
    assert row["next_run"] == NEXT_RUN

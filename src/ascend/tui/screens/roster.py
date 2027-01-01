"""Roster screen — member list with detail sidebar."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Input, Static

from ascend.tui.widgets.member_card import MemberCard


class RosterPanel(Vertical):
    """Member roster with filterable table and detail sidebar."""

    BINDINGS = [
        Binding("slash", "focus_filter", "Filter", show=False),
        Binding("f", "flag_member", "Flag", show=False),
    ]

    _applied_filter = ""

    def compose(self) -> ComposeResult:
        yield Static("[b]Roster[/b]", classes="panel-title")
        with Horizontal(classes="roster-layout"):
            with Vertical(classes="roster-left"):
                yield Input(placeholder="Filter members...", id="roster-filter", classes="filter-input")
                yield DataTable(id="roster-table", classes="roster-table")
            with Vertical(classes="roster-right"):
                yield MemberCard()

    def on_mount(self) -> None:
        table = self.query_one("#roster-table", DataTable)
        table.cursor_type = "row"
        self.refresh_data()

    def _selected_key(self) -> str | None:
        table = self.query_one("#roster-table", DataTable)
        if not table.row_count:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    def refresh_data(
        self, filter_text: str | None = None, *, reveal_id: int | None = None
    ) -> None:
        from ascend.config import DB_PATH
        from ascend.db import get_connection

        table = self.query_one("#roster-table", DataTable)
        if not DB_PATH.exists():
            table.clear()
            self.query_one(MemberCard).clear_card()
            return

        filter_input = self.query_one("#roster-filter", Input)
        if filter_text is None:
            filter_text = filter_input.value
        selected_key = self._selected_key()

        conn = get_connection(DB_PATH)
        try:
            base_query = """
                SELECT m.*, t.name as team_name
                FROM members m
                LEFT JOIN teams t ON t.id = m.team_id
                WHERE m.status != 'inactive'
            """
            query = base_query
            params: list = []

            if filter_text:
                query += """ AND (
                    m.name LIKE ? OR m.github LIKE ? OR m.title LIKE ?
                    OR m.email LIKE ? OR t.name LIKE ?
                    OR m.id IN (SELECT member_id FROM member_flags WHERE flag LIKE ?)
                )"""
                like = f"%{filter_text}%"
                params.extend([like] * 6)

            order = " ORDER BY m.name"
            # Read the filtered list, any fallback and the flags from one snapshot.
            conn.execute("BEGIN")
            rows = [dict(r) for r in conn.execute(query + order, params)]
            # A newly added member may already match the current filter.
            if filter_text and reveal_id is not None and not any(
                r["id"] == reveal_id for r in rows
            ):
                unfiltered = [dict(r) for r in conn.execute(base_query + order)]
                if any(r["id"] == reveal_id for r in unfiltered):
                    filter_text = ""
                    rows = unfiltered

            for m in rows:
                m["flags"] = ", ".join(
                    f["flag"]
                    for f in conn.execute(
                        "SELECT flag FROM member_flags WHERE member_id = ?",
                        (m["id"],),
                    )
                )
        finally:
            conn.close()

        self._applied_filter = filter_text
        filter_input.value = filter_text
        table.clear(columns=True)
        table.add_columns("Name", "Team", "Title", "Status", "Flags")
        for m in rows:
            table.add_row(
                m["name"],
                m.get("team_name") or "",
                m.get("title") or "",
                m["status"],
                m["flags"],
                key=str(m["id"]),
            )

        if not rows:
            self.query_one(MemberCard).clear_card()
        elif selected_key is not None and selected_key in table.rows:
            table.move_cursor(row=table.get_row_index(selected_key))

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "roster-filter" and event.input.value != self._applied_filter:
            self.refresh_data()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        # A rebuild can queue a first-row highlight before the palette moves the cursor.
        key = event.row_key.value if event.row_key is not None else None
        if key is not None and key == self._selected_key():
            self.query_one(MemberCard).show_member(int(key))

    def select_member(self, member_id: int) -> None:
        """Select a member by ID (from command palette)."""
        table = self.query_one("#roster-table", DataTable)
        filter_input = self.query_one("#roster-filter", Input)
        key = str(member_id)
        if key not in table.rows or filter_input.value != self._applied_filter:
            self.refresh_data(reveal_id=member_id)
        if key in table.rows:
            with table.prevent(DataTable.RowHighlighted):
                table.move_cursor(row=table.get_row_index(key))
            self.query_one(MemberCard).show_member(member_id)

    def action_focus_filter(self) -> None:
        self.query_one("#roster-filter", Input).focus()

    def action_flag_member(self) -> None:
        member_id = self._selected_key()
        if member_id is not None:
            self.app.notify(f"Use CLI: ascend roster flag {member_id} <flag>")

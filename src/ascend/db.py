"""SQLite database layer for Ascend."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

SCHEMA_VERSION = 4

_SCHEMA_SQL = """\
-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL,
    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Teams (hierarchical)
CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    parent_id INTEGER REFERENCES teams(id),
    lead_id INTEGER REFERENCES members(id),
    description TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Members
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT,
    personal_email TEXT,
    github TEXT UNIQUE,
    slack TEXT,
    phone TEXT,
    title TEXT,
    team_id INTEGER REFERENCES teams(id),
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Member flags (user-defined searchable tags)
CREATE TABLE IF NOT EXISTS member_flags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    flag TEXT NOT NULL,
    set_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(member_id, flag)
);

-- Team-member many-to-many
CREATE TABLE IF NOT EXISTS team_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'member',
    joined_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(team_id, member_id)
);

-- Meetings / 1:1s
CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL REFERENCES members(id),
    date TEXT NOT NULL,
    source TEXT,
    source_file TEXT,
    raw_text TEXT,
    summary TEXT,
    sentiment_score REAL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- FTS5 for transcript search
CREATE VIRTUAL TABLE IF NOT EXISTS meetings_fts USING fts5(
    raw_text,
    summary,
    content=meetings,
    content_rowid=id
);

-- Triggers to keep FTS in sync
CREATE TRIGGER IF NOT EXISTS meetings_ai AFTER INSERT ON meetings BEGIN
    INSERT INTO meetings_fts(rowid, raw_text, summary)
    VALUES (new.id, new.raw_text, new.summary);
END;

CREATE TRIGGER IF NOT EXISTS meetings_ad AFTER DELETE ON meetings BEGIN
    INSERT INTO meetings_fts(meetings_fts, rowid, raw_text, summary)
    VALUES ('delete', old.id, old.raw_text, old.summary);
END;

CREATE TRIGGER IF NOT EXISTS meetings_au AFTER UPDATE ON meetings BEGIN
    INSERT INTO meetings_fts(meetings_fts, rowid, raw_text, summary)
    VALUES ('delete', old.id, old.raw_text, old.summary);
    INSERT INTO meetings_fts(rowid, raw_text, summary)
    VALUES (new.id, new.raw_text, new.summary);
END;

-- Meeting items (extracted from meetings)
CREATE TABLE IF NOT EXISTS meeting_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id INTEGER NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,  -- action_item, decision, topic, concern, win
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Goals (OKRs, PIP criteria, career milestones)
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER REFERENCES members(id),
    team_id INTEGER REFERENCES teams(id),
    cycle TEXT,
    type TEXT NOT NULL,  -- objective, key_result, pip_criterion, career_milestone
    title TEXT NOT NULL,
    description TEXT,
    target_value REAL,
    current_value REAL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Performance snapshots (time-series)
CREATE TABLE IF NOT EXISTS performance_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL REFERENCES members(id),
    date TEXT NOT NULL,
    source TEXT NOT NULL,  -- github, linear, manual
    metrics TEXT NOT NULL,  -- JSON blob
    score REAL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    window_start TEXT,  -- ISO-8601 UTC; the row covers [window_start, window_end)
    window_end TEXT
);

-- Sync watermarks: per source, the end of its last completed window
CREATE TABLE IF NOT EXISTS sync_watermarks (
    source TEXT PRIMARY KEY,
    watermark TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Coaching entries
CREATE TABLE IF NOT EXISTS coaching_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL REFERENCES members(id),
    kind TEXT NOT NULL,  -- observation, star_assessment, conversation_plan
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Schedules
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    command TEXT NOT NULL,
    cron_expr TEXT NOT NULL,
    last_run TEXT,
    next_run TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Outlier flags (ANALYSIS_STANDARD.md §0.5) — anomalies-to-investigate, NOT verdicts.
-- A flag is a hypothesis; it is resolved by an investigation (§8), never by ranking.
CREATE TABLE IF NOT EXISTS flags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL REFERENCES members(id),
    dimension TEXT NOT NULL,
    period TEXT,
    cohort_key TEXT,
    value REAL,
    cohort_median REAL,
    cohort_sd REAL,
    z_score REAL,
    explanations TEXT,  -- JSON: candidate explanations incl. exonerating §1.D controls
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Investigations (§8) — the Mirror's teeth. A flag must be investigated before action.
CREATE TABLE IF NOT EXISTS investigations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flag_id INTEGER NOT NULL REFERENCES flags(id),
    why TEXT,
    comparison_valid INTEGER,
    what_would_change TEXT,
    verdict TEXT NOT NULL,  -- performance | context | misfire
    investigated_by TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Consequential actions (§8) — PIP/manage-out/rating. A consequential action with no
-- logged investigation is recorded as a process violation, not a validated decision.
CREATE TABLE IF NOT EXISTS consequential_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL REFERENCES members(id),
    action TEXT NOT NULL,  -- pip | manage_out | rating
    flag_id INTEGER REFERENCES flags(id),
    investigation_id INTEGER REFERENCES investigations(id),
    is_process_violation INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def get_connection(db_path: Path) -> sqlite3.Connection:
    """Open a connection with WAL mode and foreign keys enabled.

    An existing database is brought up to the windowed-sync schema here, so
    the change applies itself on first use by any command.
    """
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        from ascend.sync_state import migrate
        migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def init_db(db_path: Path) -> sqlite3.Connection:
    """Create the database and apply the schema."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(db_path)

    # Check current version
    try:
        row = conn.execute(
            "SELECT MAX(version) FROM schema_version"
        ).fetchone()
        current = row[0] if row and row[0] else 0
    except sqlite3.OperationalError:
        current = 0

    if current > SCHEMA_VERSION:
        return conn

    # Sync can record the current version before the rest of the schema exists.
    # A missing trigger may have left earlier meeting changes unindexed.
    search_objects = conn.execute(
        """SELECT COUNT(*) FROM sqlite_master
           WHERE (type = 'table' AND name = 'meetings_fts' COLLATE NOCASE)
              OR (type = 'trigger' AND name COLLATE NOCASE IN
                  ('meetings_ai', 'meetings_ad', 'meetings_au'))"""
    ).fetchone()[0]

    upgrade = current < SCHEMA_VERSION
    rebuild_fts = search_objects < 4
    with conn:
        # Keep creation and backfill atomic without locking a healthy database.
        begin = "BEGIN IMMEDIATE;\n" if upgrade or rebuild_fts else ""
        conn.executescript(begin + _SCHEMA_SQL)
        if rebuild_fts:
            conn.execute("INSERT INTO meetings_fts(meetings_fts) VALUES ('rebuild')")
        if upgrade:
            conn.execute(
                """INSERT INTO schema_version (version) SELECT ?
                   WHERE NOT EXISTS (SELECT 1 FROM schema_version WHERE version = ?)""",
                (SCHEMA_VERSION, SCHEMA_VERSION),
            )

    return conn


def check_db(db_path: Path) -> dict:
    """Health check — returns table counts and version."""
    if not db_path.exists():
        return {"ok": False, "error": "Database not found"}

    tables = [
        "members", "member_flags", "teams", "team_members",
        "meetings", "meeting_items", "goals",
        "performance_snapshots", "coaching_entries", "schedules",
        "flags", "investigations", "consequential_actions", "sync_watermarks",
    ]
    counts: dict[str, int | None] = {}
    missing = []
    with closing(get_connection(db_path)) as conn:
        # Keep the schema and counts on one snapshot even during a concurrent init.
        if not conn.in_transaction:
            conn.execute("BEGIN")
        try:
            row = conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()
            version = row[0] if row and row[0] else 0
        except sqlite3.OperationalError:
            return {"ok": False, "error": "Schema not initialized"}

        # Use the catalog for drift so errors from COUNT propagate unchanged.
        present = {
            row[0]
            for row in conn.execute(
                "SELECT LOWER(name) FROM sqlite_master WHERE type IN ('table', 'view')"
            )
        }
        for table in tables:
            if table not in present:
                counts[table] = None
                missing.append(table)
                continue
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            counts[table] = row[0]

    result = {
        "ok": True,
        "version": version,
        "tables": counts,
    }
    if missing:
        result["schema_drift"] = {
            "expected_version": SCHEMA_VERSION,
            "missing_tables": missing,
            "fix": "run `ascend init` to apply pending migrations",
        }
        if version < SCHEMA_VERSION:
            result["ok"] = True  # not fatal; surfaced as drift, not an error
    return result

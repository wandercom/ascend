"""Seeded meeting command histories against an isolated database."""

import json
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from io import StringIO
from time import monotonic
from unittest.mock import Mock, patch

import pytest

from ascend.cli import main
from ascend.db import init_db

ODDS = {
    "close": 12,
    "repeat": 8,
    "interrupt": 6,
    "pair": 6,
    "spaced": 6,
    "missing_json": 5,
    "missing_text": 4,
    "bad_status": 4,
    "default": 9,
    "status": 8,
    "name": 8,
    "number": 6,
    "unknown_items": 5,
    "dated": 6,
    "unknown_meetings": 4,
    "empty": 3,
}
NAMES = {1: "unit-1", 2: "unit-2", 3: "unit-3"}
OWNERS = {1: 2, 2: 1, 3: 2, 4: 1}
TABLES = ("members", "meetings", "meeting_items")


def snapshot(conn):
    return {
        table: {r["id"]: dict(r) for r in conn.execute(f"SELECT * FROM {table}")}
        for table in TABLES
    }


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path / "history")

    @contextmanager
    def create(seed):
        path = tmp_path / f"store-{seed}.db"
        monkeypatch.setattr("ascend.commands.meeting.DB_PATH", path)
        with closing(init_db(path)) as conn:
            stamp = "2026-01-01 00:00:00"
            conn.executemany(
                "INSERT INTO members (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                [(i, name, stamp, stamp) for i, name in NAMES.items()],
            )
            for mid, owner in OWNERS.items():
                conn.execute(
                    "INSERT INTO meetings (id, member_id, date, created_at) VALUES (?, ?, ?, ?)",
                    (mid, owner, f"2026-01-0{mid}", stamp),
                )
            for i in range(1, 9):
                conn.execute(
                    """INSERT INTO meeting_items
                       (id, meeting_id, kind, content, status, created_at)
                       VALUES (?, ?, 'action_item', ?, ?, ?)""",
                    (i, (i + 1) // 2, f"task-{i}", "closed" if i == 8 else "open", stamp),
                )
            conn.commit()
            conn.execute("PRAGMA busy_timeout = 0")
            yield conn, snapshot(conn)

    return create


@pytest.fixture
def state(workspace):
    with workspace(0) as initial:
        yield initial


def pick(rng, model):
    kind = rng.choices(list(ODDS), weights=list(ODDS.values()))[0]
    items = model["meeting_items"]
    if kind == "repeat":
        return kind, rng.choice([i for i, r in items.items() if r["status"] == "closed"])
    if kind == "pair":
        return kind, tuple(rng.choices(list(items), k=2))
    if kind in ("close", "interrupt"):
        return kind, rng.choice(list(items))
    if kind in ("name", "number", "dated"):
        return kind, (rng.choice([1, 2]), rng.choice(["open", "closed", "all"]))
    if kind == "status":
        return kind, rng.choice(["open", "closed", "all"])
    return kind, None


def invoke(*args, interrupt=False):
    out, err = StringIO(), StringIO()
    if interrupt:
        out = Mock(spec=StringIO)
        out.write.side_effect = BrokenPipeError
    with patch("sys.stdout", out), patch("sys.stderr", err):
        try:
            code = main(["meeting", *args])
        except SystemExit as exc:
            return exc.code, out.getvalue(), err.getvalue()
        except BrokenPipeError:
            if not interrupt:
                raise
            return -1, "", ""
    return code or 0, out.getvalue(), err.getvalue()


def close_pair(ids):
    # Both real handlers open their own connections. Keep their output separate.
    streams = threading.local()
    ready = threading.Barrier(2)

    def close_one(i):
        streams.out = StringIO()
        ready.wait()
        assert main(["meeting", "item-close", str(i), "--json"]) in (None, 0)
        return json.loads(streams.out.getvalue())

    with ThreadPoolExecutor(max_workers=2) as pool, patch("sys.stdout") as output:
        output.write.side_effect = lambda text: streams.out.write(text)
        return list(pool.map(close_one, ids))


def listing(model, kind, value):
    meetings = kind in ("dated", "unknown_meetings")
    args = ["list" if meetings else "items"]
    owner, status = None, "open"
    if kind in ("name", "number", "dated"):
        owner, status = value
        args += ["--member", str(owner) if kind == "number" else NAMES[owner].upper()]
    elif kind.startswith("unknown"):
        owner, status = 99, "all"
        args += ["--member", value or "unit-9"]
    elif kind == "empty":
        owner = 3
        args += ["--member", NAMES[owner]]
    elif kind == "status":
        status = value
    if kind == "dated":
        args += ["--from", "2026-01-02", "--to", "2026-01-03"]
    if not meetings and kind != "default":
        args += ["--status", status]

    code, out, err = invoke(*args, "--json")
    if code and kind.startswith("unknown") and err.strip() and not out:
        return
    if code and not kind.startswith("unknown"):
        return f"list exit {code}: {err.strip()}"
    rows = json.loads(out)
    if kind.startswith("unknown") and isinstance(rows, dict) and rows.get("error"):
        assert not any(isinstance(v, list) and v for v in rows.values())
        return
    assert isinstance(rows, list)
    expected = []
    for mid, m in model["meetings"].items():
        if owner is not None and m["member_id"] != owner:
            continue
        name = NAMES[m["member_id"]]
        if meetings:
            if kind != "dated" or "2026-01-02" <= m["date"] <= "2026-01-03":
                expected.append((mid, name, m["date"]))
        else:
            for i, item in model["meeting_items"].items():
                if item["meeting_id"] == mid and status in ("all", item["status"]):
                    expected.append((i, name, m["date"], item["status"], item["content"]))
    fields = ["id", "member_name", "date"]
    if not meetings:
        fields += ["status", "content"]
    actual = [tuple(r[f] for f in fields) for r in rows]
    if sorted(actual) != sorted(expected):
        if not expected:
            return f"expected no rows, got IDs {sorted(r[0] for r in actual)}"
        return f"expected {sorted(expected)}, got {sorted(actual)}"


def action(model, kind, value):
    items = model["meeting_items"]
    if kind == "pair":
        replies = close_pair(value)
        for i in value:
            items[i]["status"] = "closed"
        assert replies == [{"id": i, "status": "closed"} for i in value]
    elif kind in ("close", "repeat", "interrupt", "spaced"):
        i = 1 if value is None else value
        args = ["item", "close"] if kind == "spaced" else ["item-close"]
        code, out, err = invoke(*args, str(i), "--json", interrupt=kind == "interrupt")
        if kind == "interrupt":
            assert code == -1
        elif code:
            return f"exit {code}: {(err or out).strip()}"
        else:
            assert json.loads(out) == {"id": i, "status": "closed"}
        items[i]["status"] = "closed"
    elif kind == "missing_json":
        args = ["item", "close"] if value == "spaced" else ["item-close"]
        code, out, err = invoke(*args, "999", "--json")
        if code and not out:
            assert "not found" in err.lower()
            return
        try:
            payload = json.loads(out)
        except json.JSONDecodeError:
            return f"exit {code}, non-JSON stdout {out.strip()!r}"
        assert "not found" in str(payload).lower()
    elif kind == "missing_text":
        code, out, err = invoke("item-close", "999")
        assert "not found" in (out + err).lower()
    elif kind == "bad_status":
        code, out, err = invoke("items", "--status", "pending")
        assert code and err and not out
    else:
        return listing(model, kind, value)


def step(conn, model, move):
    try:
        issue = action(model, *move)
    finally:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
        assert snapshot(conn) == model
    return issue


@pytest.mark.parametrize("kind", ["unknown_meetings", "unknown_items"])
@pytest.mark.parametrize("member", ["unit-9", "99", "0"])
def test_unknown_member(state, kind, member):
    assert step(*state, (kind, member)) is None


@pytest.mark.parametrize("kind", ["close", "spaced"])
def test_close_selected_item(state, kind):
    assert step(*state, (kind, 6)) is None


@pytest.mark.parametrize("kind", ["close", "spaced"])
def test_missing_item_json(state, kind):
    assert step(*state, ("missing_json", kind)) is None


def test_missing_item_text(state):
    assert step(*state, ("missing_text", None)) is None


def test_invalid_status(state):
    assert step(*state, ("bad_status", None)) is None


def test_repeated_close(state):
    assert step(*state, ("close", 3)) is None
    assert step(*state, ("repeat", 3)) is None


def test_interrupted_close(state):
    assert step(*state, ("interrupt", 4)) is None


@pytest.mark.parametrize("ids", [(2, 2), (2, 7)])
def test_concurrent_closes(state, ids):
    assert step(*state, ("pair", ids)) is None


def test_delayed_close_worker(state):
    class DelayedPeer(threading.Barrier):
        def __init__(self, parties, action=None, timeout=None):
            # Simulate the peer arriving after any configured deadline.
            super().__init__(parties, action, None if timeout is None else 0)

    assert step(*state, ("close", 3)) is None
    with patch("threading.Barrier", DelayedPeer):
        assert step(*state, ("pair", (2, 7))) is None


def test_seed_timestamps(state):
    _, model = state
    for rows in model.values():
        for row in rows.values():
            assert row["created_at"] == "2026-01-01 00:00:00"
    for member in model["members"].values():
        assert member["updated_at"] == "2026-01-01 00:00:00"


def test_meeting_histories(workspace):
    start = monotonic()
    failures = {}
    for seed in range(10):
        rng = random.Random(seed)
        with workspace(seed) as (conn, model):
            for index in range(1, 51):
                move = pick(rng, model)
                issue = step(conn, model, move)
                if issue:
                    failures.setdefault(move[0], (seed, index, move, issue))
    assert monotonic() - start < 30
    assert not failures

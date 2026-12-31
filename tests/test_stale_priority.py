"""Offline stale priority reports, including overlapping Linear pages."""

import json
import random
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

import pytest

from ascend import clock, config
from ascend.cli import main
from ascend.commands import report
from ascend.db import get_connection, init_db
from ascend.integrations import linear
from tests.test_linear_window import page
from tests.test_reports import _capture, _capture_json, isolated_home as isolated_home

TUESDAY = datetime(2026, 6, 16, 12, tzinfo=UTC)
MONDAY = TUESDAY - timedelta(days=1)
OLD = "2026-06-01T12:00:00Z"
STALE = ["report", "stale"]


def _issue(identifier, updated, kind="started", name="In Progress"):
    state = {"name": name}
    if kind is not None:
        state["type"] = kind
    return {
        "identifier": identifier, "title": f"Task {identifier}", "priority": 2,
        "state": state, "createdAt": "2026-05-01T12:00:00Z", "updatedAt": updated,
        "assignee": None,
        "labels": {"nodes": []}, "url": f"https://example.invalid/{identifier}",
    }


def _response(issues, cursor=None):
    return BytesIO(json.dumps({"data": page(issues, cursor)}).encode())


def _freeze(monkeypatch, moment):
    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

    monkeypatch.setattr(clock, "now", lambda: moment)
    monkeypatch.setattr(linear, "datetime", FixedTime)
    monkeypatch.setattr(report, "datetime", FixedTime)


def _settings(directory):
    return config.AscendConfig(
        reports_dir=str(directory), timezone="UTC",
        linear_team_id="unit", linear_api_key_env="ASCEND_TEST_LINEAR",
    )


@pytest.fixture
def reports(isolated_home, monkeypatch) -> Path:
    directory = isolated_home / "output"
    init_db(isolated_home / "ascend.db").close()
    config.save_config(_settings(directory), isolated_home / "config.yaml")
    monkeypatch.setenv("ASCEND_TEST_LINEAR", "fixture")
    monkeypatch.setattr(linear.time, "sleep", lambda seconds: None)
    _freeze(monkeypatch, TUESDAY)
    return directory


@pytest.fixture
def serve(reports, monkeypatch) -> Callable[..., None]:
    def respond(*issues):
        monkeypatch.setattr(linear, "urlopen", lambda request, timeout: _response(issues))

    return respond


def _check_rows(rows, expected):
    assert isinstance(rows, list)
    assert sorted((r["identifier"], r["state"]) for r in rows) == sorted(expected.items())


def _check_markdown(text, expected):
    assert text.startswith("# Stale High-Priority Tickets")
    assert f"**Count:** {len(expected)}" in text.splitlines()
    table = re.findall(r"^\| (\w+-\d+)\s*\|[^|]+\| ([^|]+)\|", text, re.M)
    assert sorted((key, state.strip()) for key, state in table) == sorted(expected.items())
    assert sorted(re.findall(r"^### (\S+)", text, re.M)) == sorted(expected)
    for identifier, name in expected.items():
        detail = text.split(f"### {identifier} — ")[1].split("\n### ")[0]
        assert f"- **State:** {name}" in detail.splitlines()
    if not expected:
        assert "No stale high-priority tickets found." in text


def _report_path(directory, moment=TUESDAY):
    return directory / "2026-06" / "project" / f"{moment.date()}_stale_tickets.md"


def _saved(directory, moment=TUESDAY):
    path = _report_path(directory, moment)
    assert path.is_file(), path
    return path.read_text(encoding="utf-8")


@pytest.fixture
def previous_report(reports, serve) -> Path:
    serve(_issue("H-1", OLD))
    _capture(STALE + ["--save"])
    _check_markdown(_saved(reports), {"H-1": "In Progress"})
    return _report_path(reports)


@pytest.mark.parametrize(("flags", "expected"), [
    ([], {"A-2": "Backlog"}),
    (["--all"], {"A-1": "Later", "A-2": "Backlog"}),
], ids=["default", "all"])
def test_state_type_takes_precedence_over_display_name(serve, flags, expected) -> None:
    serve(_issue("A-1", OLD, "backlog", "Later"), _issue("A-2", OLD, "started", "Backlog"))
    _check_rows(_capture_json(STALE + flags), expected)
    _check_markdown(_capture(STALE + flags), expected)


@pytest.mark.parametrize("name", ["ToDo", "Backlog", "TRIAGE"])
def test_missing_type_falls_back_to_name(serve, name) -> None:
    serve(
        _issue("G-1", OLD, None, name),
        _issue("G-2", OLD, None, "Later"),
        _issue("G-3", OLD, "started", name),
    )
    _check_rows(_capture_json(STALE), {"G-2": "Later", "G-3": name})


@pytest.mark.parametrize(("kind", "name"), [
    ("backlog", "Backlog"), ("unstarted", "Waiting"), (None, "Todo"),
])
def test_backlog_cutoff_precedes_rounding(serve, kind, name) -> None:
    serve(
        _issue("B-1", "2026-06-02T12:00:00Z", kind, name),
        _issue("B-2", "2026-06-02T11:59:00Z", kind, name),
    )
    rows = _capture_json(STALE + ["--all"])
    _check_rows(rows, {"B-1": name, "B-2": name})
    assert [r["hours_stale"] for r in rows] == [336.0, 336.0]
    _check_rows(_capture_json(STALE), {"B-1": name})


@pytest.mark.parametrize("flags", [[], ["--all"]], ids=["default", "all"])
def test_linear_priority_selection(reports, flags) -> None:
    urgent = dict(_issue("P-1", OLD), priority=1)
    labelled = dict(_issue("P-2", OLD), priority=3, labels={"nodes": [{"name": "high-impact"}]})
    fresh = _issue("P-3", "2026-06-16T11:00:00Z", "backlog", "Later")
    reply = _response([fresh, urgent, labelled])
    with patch.object(linear, "urlopen", return_value=reply) as request:
        _check_rows(_capture_json(STALE + flags), {"P-1": "In Progress", "P-2": "In Progress"})

    # Linear applies the priority filter before the client sees any nodes.
    query = json.loads(request.call_args.args[0].data)["query"]
    fields = re.search(r"\bstate\s*\{([^{}]+)\}", query)
    assert fields and {"name", "type"} <= set(re.findall(r"\w+", fields[1]))
    priorities = re.search(r"priority\s*:\s*\{\s*in\s*:\s*(\[[^]]+\])", query)
    assert priorities and sorted(json.loads(priorities[1])) == [1, 2]
    labels = re.search(r"labels\s*:\s*\{\s*name\s*:\s*\{\s*in\s*:\s*(\[[^]]+\])", query)
    assert labels
    assert set(json.loads(labels[1])) == {"high-impact", "High Impact", "urgent", "Urgent"}


@pytest.mark.parametrize("flags", [[], ["--all"]], ids=["default", "all"])
@pytest.mark.parametrize(("now", "day", "prefix", "hours"), [
    (MONDAY, "2026-06-12", "C", 72),
    (TUESDAY, "2026-06-14", "D", 48),
], ids=["monday", "tuesday"])
def test_json_save_at_stale_cutoff(
    reports, serve, monkeypatch, now, day, prefix, hours, flags,
) -> None:
    _freeze(monkeypatch, now)
    serve(_issue(f"{prefix}-1", f"{day}T12:00:00Z"), _issue(f"{prefix}-2", f"{day}T11:59:00Z"))
    expected = {f"{prefix}-2": "In Progress"}
    _check_rows(_capture_json(STALE + ["--save", *flags]), expected)
    text = _saved(reports, now)
    _check_markdown(text, expected)
    assert f"**Threshold:** {hours}h" in text
    assert f"{prefix}-1" not in text


@pytest.mark.parametrize("json_mode", [True, False], ids=["json", "text"])
@pytest.mark.parametrize(("flags", "expected"), [
    ([], {}),
    (["--all"], {"E-1": "Waiting"}),
], ids=["default", "all"])
def test_save_old_unstarted(reports, serve, json_mode, flags, expected) -> None:
    serve(_issue("E-1", OLD, "unstarted", "Waiting"))
    args = STALE + ["--save", *flags]
    if json_mode:
        _check_rows(_capture_json(args), expected)
    else:
        _check_markdown(_capture(args), expected)
    text = _saved(reports)
    _check_markdown(text, expected)
    if not expected:
        assert "E-1" not in text


@pytest.fixture
def tickets() -> tuple[dict, dict]:
    return (
        _issue("F-1", "2026-05-27T12:00:00Z", "backlog", "Someday"),
        _issue("F-2", "2026-06-11T12:00:00Z"),
    )


def test_retry_interrupted_page(reports, tickets) -> None:
    backlog, started = tickets
    replies = [_response([started], "more"), URLError("interrupted"), _response([started, backlog])]
    with patch.object(linear, "urlopen", side_effect=replies) as request:
        rows = _capture_json(STALE + ["--all", "--save"])
    calls = [json.loads(call.args[0].data) for call in request.call_args_list]
    assert [call["variables"].get("cursor") for call in calls] == [None, "more", "more"]
    expected = {"F-1": "Someday", "F-2": "In Progress"}
    _check_rows(rows, expected)
    _check_markdown(_saved(reports), expected)


@pytest.mark.parametrize("partial", [False, True], ids=["first-page", "next-page"])
@pytest.mark.parametrize("json_mode", [True, False], ids=["json", "text"])
def test_exhausted_retries_keep_previous_report(
    previous_report, tickets, capsys, partial, json_mode,
) -> None:
    before = previous_report.read_bytes()
    replies: list[BytesIO | URLError] = [_response([tickets[1]], "more")] if partial else []
    replies.extend(URLError("interrupted") for _ in range(3))
    expected = {"F-2": "In Progress"} if partial else {}
    with patch.object(linear, "urlopen", side_effect=replies) as request:
        if json_mode:
            _check_rows(_capture_json(STALE + ["--save"]), expected)
        else:
            output = _capture(STALE + ["--save"])
            _check_markdown(output, expected)
            assert "Saved to" not in output
    assert request.call_count == len(replies)
    assert previous_report.read_bytes() == before
    assert "not saved" in capsys.readouterr().err


def test_complete_empty_fetch_replaces_previous_report(reports, previous_report, serve) -> None:
    serve()
    _check_rows(_capture_json(STALE + ["--save"]), {})
    _check_markdown(_saved(reports), {})


@pytest.mark.parametrize("complete", [False, True], ids=["interrupted", "complete"])
def test_save_requires_every_team_to_finish(reports, tickets, complete) -> None:
    settings = _settings(reports)
    settings.linear_team_ids = ["second"]
    config.save_config(settings)
    backlog, started = tickets
    replies = [
        page([started], "more"), page([]) if complete else None,
        page([backlog], "more"), page([started]),
    ]
    with patch.object(linear, "_graphql", side_effect=replies) as request:
        rows = _capture_json(STALE + ["--all", "--save"])
    teams = [call.args[2]["teamId"] for call in request.call_args_list]
    assert teams == ["unit", "unit", "second", "second"]
    expected = {"F-1": "Someday", "F-2": "In Progress"}
    _check_rows(rows, expected)
    if complete:
        _check_markdown(_saved(reports), expected)
    else:
        assert not _report_path(reports).exists()


@pytest.mark.parametrize("last_page", [
    {"issues": {"pageInfo": {"hasNextPage": False}}},
    {"issues": {"nodes": []}},
    {"issues": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}}},
    page([], "more"),
], ids=["missing-nodes", "missing-page-info", "missing-cursor", "repeated-cursor"])
def test_unfinished_pagination_does_not_save(reports, last_page) -> None:
    with patch.object(linear, "_graphql", side_effect=[page([], "more"), last_page]):
        _check_rows(_capture_json(STALE + ["--save"]), {})
    assert not _report_path(reports).exists()


@pytest.mark.parametrize("default_encoding", ["ascii", "utf-8"])
def test_json_save_writes_utf8(reports, previous_report, serve, default_encoding) -> None:
    serve(dict(_issue("H-2", OLD), title="Café ☕"))
    with patch("io.text_encoding", lambda encoding, stacklevel=2: encoding or default_encoding):
        rows = _capture_json(STALE + ["--save"])
    _check_rows(rows, {"H-2": "In Progress"})
    text = _saved(reports)
    _check_markdown(text, {"H-2": "In Progress"})
    assert "### H-2 — Café ☕" in text


def test_failed_replace_keeps_previous_report(previous_report, serve) -> None:
    before = previous_report.read_bytes()
    serve(_issue("H-2", OLD))

    def fail_replace(source, destination):
        assert Path(destination) == previous_report
        assert previous_report.read_bytes() == before
        _check_markdown(Path(source).read_text(encoding="utf-8"), {"H-2": "In Progress"})
        raise OSError("replace failed")

    with patch("os.replace", fail_replace):
        with pytest.raises(OSError, match="replace failed"):
            _capture_json(STALE + ["--save"])
    assert previous_report.read_bytes() == before
    assert list(previous_report.parent.iterdir()) == [previous_report]


def test_save_respects_parent_after_directory_link(reports, serve) -> None:
    nested = reports / "nested" / "inner"
    nested.mkdir(parents=True)
    link = reports / "shortcut"
    link.symlink_to(nested, target_is_directory=True)
    config.save_config(_settings(link / ".." / "out"))
    serve(_issue("H-2", OLD))
    _capture(STALE + ["--save"])
    _check_markdown(_saved(nested.parent / "out"), {"H-2": "In Progress"})


@pytest.mark.parametrize("seed", range(10))
def test_stale_report_sequences(reports, tickets, monkeypatch, seed) -> None:
    rng = random.Random(seed)
    actions = ["overlap", "retry", "pair"]
    actions += rng.choices(actions, k=47)
    rng.shuffle(actions)
    backlog, started = tickets
    homes = [reports / "left", reports / "right"]
    for home in homes:
        init_db(home / "ascend.db").close()

    # The CLI uses process-wide stdout and imports its workspace paths once.
    # Route each concurrent invocation to its own stream, database and report.
    worker = threading.local()
    monkeypatch.setattr(report, "load_config", lambda: worker.settings)
    monkeypatch.setattr(report, "_get_conn", lambda: get_connection(worker.home / "ascend.db"))
    monkeypatch.setattr(report, "log_operation", lambda *args, **kwargs: None)

    def respond(request, timeout):
        cursor = json.loads(request.data)["variables"].get("cursor")
        expected_cursor = worker.cursors.pop(0)
        assert cursor == expected_cursor
        if cursor is None:
            if worker.ready:
                worker.ready.wait()
            return _response([started, backlog] if worker.ready else [started], "next")
        if worker.retry:
            worker.retry = False
            raise URLError("interrupted")
        return _response([backlog] if worker.ready else [started, backlog])

    monkeypatch.setattr(linear, "urlopen", respond)

    def read(home, step, include_all, retry, ready=None):
        directory = home / str(step)
        worker.home = home
        worker.settings = _settings(directory)
        worker.out = StringIO()
        worker.retry = retry
        worker.cursors = [None, "next", "next"] if retry else [None, "next"]
        worker.ready = ready
        args = STALE + ["--json", "--save"]
        if include_all:
            args.append("--all")
        try:
            code = main(args)
            assert code in (None, 0)
            assert not worker.cursors
        except BaseException:
            if ready:
                ready.abort()
            raise
        return directory, include_all, json.loads(worker.out.getvalue())

    results = []
    with patch("sys.stdout") as output, ThreadPoolExecutor(max_workers=2) as pool:
        output.write.side_effect = lambda text: worker.out.write(text)
        for step, action in enumerate(actions):
            include_all = rng.choice([True, False])
            if action == "pair":
                ready = threading.Barrier(2)
                left = pool.submit(read, homes[0], step, include_all, False, ready)
                right = pool.submit(read, homes[1], step, not include_all, False, ready)
                results.extend([left.result(), right.result()])
            else:
                results.append(read(homes[0], step, include_all, action == "retry"))

    for directory, include_all, rows in results:
        expected = {"F-2": "In Progress"}
        if include_all:
            expected["F-1"] = "Someday"
        _check_rows(rows, expected)
        _check_markdown(_saved(directory), expected)

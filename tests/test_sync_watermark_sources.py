"""Sources and windows, summary and doctor contracts, items 1–3 and 7."""
import json
import re
from datetime import datetime
from pathlib import Path

import pytest

from .sync_watermark_support import DAY, HOUR, START, Workspace, source, utc


def marks(ws: Workspace) -> dict:
    return ws.data("doctor")["watermarks"]


def assert_resume(requests: Path, name: str, start: datetime) -> None:
    # Observe the actual lower bound emitted at the declared transport seam.
    calls = [json.loads(line) for line in requests.read_text().splitlines()]
    if name == "slack":
        bounds = [float(params["oldest"]) for method, params in calls
                  if method == "conversations.history"]
        assert bounds and min(bounds) == start.timestamp()
    else:
        bounds = [utc(params["after"]) for method, params in calls
                  if method == "linear" and params and "after" in params]
        assert bounds and min(bounds) == start


@pytest.mark.parametrize("down", ["github", "linear", "slack"])
def test_retry(tmp_path: Path, down: str) -> None:
    """A failed read must not strand merges, publish partial rows or stall unrelated sources."""
    ws = Workspace(tmp_path, configured=True)
    first = ws.data("sync")["sources"]
    names = {"github", "linear", "slack", "snapshots"}
    for name in names:
        source(first[name], "complete", START - 12 * HOUR, START, START, True)
    before = ws.rows()
    assert before
    ws.pull(START + HOUR)
    ws.now += 2 * HOUR
    failed_at = ws.now
    ws.settings["OUTAGE"] = down
    requests = tmp_path / "requests.jsonl"
    requests.write_text("")
    failure = ws.invoke("sync", "--json")
    result = json.loads(failure.stdout)["sources"]
    held = {down} if down == "slack" else {down, "snapshots"}
    for name in names:
        if name in held:
            status = result[name]["status"]
            assert status in ("failed", "incomplete")
            source(result[name], status, START, ws.now, START, False)
        else:
            source(result[name], "complete", START, ws.now, ws.now, True)
    if "snapshots" in held:
        assert ws.rows() == before
    if down != "github":
        assert_resume(requests, down, START)

    del ws.settings["OUTAGE"]
    requests.write_text("")
    ws.pull(failed_at + HOUR)
    ws.now += DAY
    recovered = ws.data("sync")["sources"]
    for name in names:
        since = START if name in held else failed_at
        source(recovered[name], "complete", since, ws.now, ws.now, True)
    if down != "github":
        assert_resume(requests, down, START)
    assert ws.sql("SELECT sum(json_extract(metrics,'$.prs_merged')) FROM performance_snapshots") == [(2,)]


def test_text_summary(tmp_path: Path) -> None:
    """An operator must be able to distinguish an outage from disabled integrations."""
    ws = Workspace(tmp_path)
    result = ws.data("sync")["sources"]
    for name in ("linear", "slack"):
        source(result[name], "not_configured", START - 12 * HOUR, START, None, False)
    source(result["snapshots"], "complete", START - 12 * HOUR, START, START, True)
    ws.now += HOUR
    ws.settings["OUTAGE"] = "github"
    failure = ws.invoke("sync", "--json")
    statuses = json.loads(failure.stdout)["sources"]
    text = ws.invoke("sync").stdout.lower()
    for name in ("github", "snapshots"):
        assert statuses[name]["status"] in ("failed", "incomplete")
    for name, info in statuses.items():
        status = info["status"].replace("_", " ")
        assert any(name in line and status in line.replace("_", " ")
                   for line in text.splitlines()), text
    assert re.search(r"kept|unchanged|retained|held|not (?:moved|advanced)|stayed", text), text


def test_doctor(tmp_path: Path) -> None:
    """Exactly 48 hours is fresh, older is stale, and an absent sync has no age."""
    ws = Workspace(tmp_path)
    ws.run("sync-github")
    ws.now += HOUR
    ws.run("sync-snapshot")
    ws.now = START + 49 * HOUR
    report = marks(ws)
    text = ws.run("doctor").lower().splitlines()
    for name, age in (("github", 49), ("snapshots", 48)):
        info = report[name]
        assert utc(info["watermark"]) == ws.now - age * HOUR
        assert info["age_hours"] == age
        assert info["stale"] is (age > 48)
        assert any(name in line and "2026-12-04" in line and ("stale" in line) == (age > 48)
                   for line in text), text
    for name in ("linear", "slack"):
        assert report[name]["watermark"] is None and report[name]["age_hours"] is None
        assert report[name]["stale"] is False
        assert any(name in line and "never" in line for line in text), text


def test_explicit_instants(tmp_path: Path) -> None:
    """Standalone commands must honor offsets, local wall times and existing gaps."""
    ws = Workspace(tmp_path, configured=True)
    for command, since in (("sync-github", "2026-12-04T09:00:00-07:00"),
                           ("sync-linear", "2026-12-04T16:00:00Z"),
                           ("sync-slack", "2026-12-04T10:00:00"),
                           ("sync-snapshot", "2026-12-04T16:00:00+00:00")):
        result = ws.data(command, "--since", since)
        entries = result if command == "sync-snapshot" else [result]
        assert entries
        for entry in entries:
            source(entry["source"], "complete", START - 2 * HOUR, START, START, True)
    ws.now += 3 * HOUR
    later = ws.data("sync-github", "--since", "2026-12-04T19:00:00Z")
    source(later["source"], "complete", START + HOUR, ws.now, START, False)
    assert utc(marks(ws)["github"]["watermark"]) == START
    # A clock correction must never rewind successful coverage.
    ws.now = START - HOUR
    ws.invoke("sync-github", "--hours", "3")
    ws.now = START + HOUR
    assert utc(marks(ws)["github"]["watermark"]) == START


def test_invalid_windows(tmp_path: Path) -> None:
    """Invalid or conflicting input must not silently fall back and move progress."""
    ws = Workspace(tmp_path, configured=True)
    ws.run("sync")
    ws.now += HOUR
    before = ws.rows(), marks(ws)
    for command in ("sync", "sync-github", "sync-linear", "sync-slack", "sync-snapshot"):
        for args in (("2026-12-01", "--hours", "3"), ("bad-date",), ("2026-12-05",)):
            result = ws.invoke(command, "--since", *args)
            assert result.returncode > 0 and "Traceback" not in result.stderr
            assert (ws.rows(), marks(ws)) == before


def test_unknown_timezone(tmp_path: Path) -> None:
    """Addendum 5. A zone typo must be diagnosable without syncing or reporting wrong days."""
    ws = Workspace(tmp_path, configured=True)
    ws.run("sync")
    before = ws.rows()
    assert before
    ws.pull(START + HOUR)
    ws.now += 2 * HOUR
    bad_zone = "Mars/Olympus"
    path = tmp_path / ".ascend" / "config.yaml"
    config = json.loads(path.read_text())
    path.write_text(json.dumps(config | {"timezone": bad_zone}))

    diagnosis = ws.data("doctor")
    zone, = [check for check in diagnosis["checks"] if check["name"] == "Time zone"]
    assert zone["status"] != "ok"
    assert bad_zone in zone["detail"]
    assert bad_zone in ws.run("doctor")
    for name in ("github", "linear", "slack", "snapshots"):
        assert utc(diagnosis["watermarks"][name]["watermark"]) == START

    for command in ("sync", "report-analysis"):
        result = ws.invoke(command)
        message = result.stdout + result.stderr
        assert result.returncode > 0 and bad_zone in message and "Traceback" not in message, message
        assert ws.rows() == before
        assert marks(ws) == diagnosis["watermarks"]

    for valid in (config["timezone"], ""):
        path.write_text(json.dumps(config | {"timezone": valid}))
        checks = ws.data("doctor")["checks"]
        zone, = [check for check in checks if check["name"] == "Time zone"]
        assert zone["status"] == "ok"

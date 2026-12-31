"""Offline CLI output and clipboard copies for delivery reports and PIP status."""

import json
import re
import subprocess
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend import audit, config
from ascend.cli import main
from ascend.commands import plan
from ascend.db import init_db
from tests.test_delivery_report import change, doc, row
from tests.test_planning import _capture, _capture_json


@pytest.fixture
def clipboard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record pbcopy input even when a handler imports copy_to_clipboard directly."""
    copies: list[str] = []

    def record(command, **kwargs):
        assert command == ["pbcopy"]
        copies.append(kwargs["input"].decode("utf-8"))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", record)
    return copies


@pytest.fixture
def evidence_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    def unexpected(*args, **kwargs):
        pytest.fail("Delivery reports must not access the workspace or a provider")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "load_config", unexpected)
    monkeypatch.setattr(audit, "log_operation", unexpected)
    monkeypatch.setattr("sqlite3.connect", unexpected)
    monkeypatch.setattr("socket.socket.connect", unexpected)
    monkeypatch.setattr(subprocess, "Popen", unexpected)
    return tmp_path


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    assert main(argv) in (None, 0)
    return capsys.readouterr().out.removesuffix("\n")


def test_delivery_explicit_json(
    evidence_dir: Path, clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    (evidence_dir / "pond.json").write_text(json.dumps(doc(days=5)), encoding="utf-8")
    output = _run(["report-delivery", "--evidence", "pond.json", "--json"], capsys)
    report = json.loads(output)
    assert type(report["verified_outcomes"]) is int
    assert type(report["verified_per_five_available_days"]) in (int, float)
    assert report == {
        "schema": "ascend-delivery-report/1",
        "changes": [],
        "verified_outcomes": 0,
        "verified_per_five_available_days": 0,
    }
    assert clipboard == []


def test_delivery_copy_unknown_days(
    evidence_dir: Path, clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    (evidence_dir / "ridge.json").write_text(json.dumps(doc(days=None)), encoding="utf-8")
    expected = json.loads(_run(["report-delivery", "--evidence", "ridge.json"], capsys))
    assert clipboard == []
    output = _run(["report", "delivery", "--evidence", "ridge.json", "--copy"], capsys)
    assert clipboard == [output]
    report = json.loads(output)
    assert report == expected
    assert report["schema"] == "ascend-delivery-report/1"
    assert report["verified_per_five_available_days"] is None


@pytest.mark.parametrize(
    "days, rate", [(2.5, 2), (3, Decimal("1.666666666666666666666666667"))],
    ids=["fractional-days", "repeating-rate"],
)
def test_delivery_json_copy_numeric_rate(
    evidence_dir: Path, clipboard: list[str], capsys: pytest.CaptureFixture[str],
    days: float, rate: int | Decimal,
) -> None:
    verified = change("grove", "release", row("correctness", "pass", "acceptance"))
    (evidence_dir / "grove.json").write_text(json.dumps(doc([verified], days)), encoding="utf-8")
    output = _run(["report-delivery", "--evidence", "grove.json", "--json", "--copy"], capsys)
    assert clipboard == [output]
    report = json.loads(output, parse_float=Decimal)
    assert report["schema"] == "ascend-delivery-report/1"
    assert [item["id"] for item in report["changes"]] == ["grove"]
    assert type(report["verified_outcomes"]) is int
    assert report["verified_outcomes"] == 1
    assert report["verified_per_five_available_days"] == rate


@pytest.mark.parametrize(
    "contents, diagnostic",
    [
        (None, "unable to read the evidence file"),
        ("{", "invalid evidence JSON"),
        (json.dumps(doc(days=0)), "available_days"),
    ],
    ids=["missing-file", "malformed-json", "invalid-days"],
)
def test_delivery_error_does_not_copy(
    evidence_dir: Path, clipboard: list[str], capsys: pytest.CaptureFixture[str],
    contents: str | None, diagnostic: str,
) -> None:
    if contents is not None:
        (evidence_dir / "brook.json").write_text(contents, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["report-delivery", "--evidence", "brook.json", "--json", "--copy"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(f"report-delivery: {diagnostic}")
    assert clipboard == []


@pytest.fixture
def pip_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "goals.db"
    monkeypatch.setattr(plan, "DB_PATH", db)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setattr(audit, "HISTORY_DIR", tmp_path / "history")
    with closing(init_db(db)) as conn:
        conn.executemany(
            "INSERT INTO members(id, name) VALUES (?, ?)", [(27, "fern"), (28, "moss")],
        )
        conn.commit()
    _capture_json(["plan", "pip", "create", "fern", "--criteria", "Review release notes"])
    _capture_json(["plan", "pip", "create", "moss", "--criteria", "Check links", "Run tests"])


@pytest.mark.parametrize("tty", [False, True], ids=["pipe", "terminal"])
def test_pip_show_copies_plain_status(
    pip_store: None, clipboard: list[str], capsys: pytest.CaptureFixture[str], tty: bool,
) -> None:
    expected = _capture(["plan", "pip", "show", "fern"]).removesuffix("\n")
    assert clipboard == []
    with patch("sys.stdout.isatty", return_value=tty):
        output = _run(["plan", "pip", "show", "fern", "--copy"], capsys)
    plain = re.sub(r"\x1b\[[0-9;]*m", "", output)
    assert plain == expected
    assert "PIP Status" in plain
    assert "fern" in plain
    assert "1 active" in plain
    assert "Review release notes" in plain
    assert clipboard == [plain]


def test_pip_show_copies_json(
    pip_store: None, clipboard: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    expected = _capture_json(["plan-pip-show", "moss"])
    assert clipboard == []
    output = _run(["plan-pip-show", "moss", "--json", "--copy"], capsys)
    assert clipboard == [output]
    status = json.loads(output)
    assert status == expected
    assert status["member_id"] == 28
    assert status["active"] == 2


def test_pip_show_missing_member_does_not_copy(pip_store: None, clipboard: list[str]) -> None:
    result = _capture_json(["plan-pip-show", "absent", "--copy"])
    assert result["error"]
    assert clipboard == []

"""A copied sample should use the user's home even when run from elsewhere."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

RUN_STALE = """
from datetime import datetime
from unittest.mock import patch

from ascend.cli import main
from tests.test_linear_window import page

def empty_issues(key, query, variables):
    assert variables["teamId"] == "KITE"
    return page([])

with (
    patch("ascend.commands.report.datetime") as clock,
    patch("ascend.integrations.linear._graphql", side_effect=empty_issues) as fetch,
):
    clock.now.return_value = datetime(2031, 4, 8, 12)
    main()
    fetch.assert_called_once()
"""


@pytest.fixture
def sample_home(tmp_path: Path) -> Path:
    home = tmp_path / "Dune Home"
    workspace = home / ".ascend"
    workspace.mkdir(parents=True)
    shutil.copyfile(ROOT / "config.sample.yaml", workspace / "config.yaml")
    (tmp_path / "Desk").mkdir()
    return home


def _run(home: Path, *args: str, runner: tuple[str, str] = ("-m", "ascend.cli")) -> str:
    # Ascend computes its defaults at import time, so start each command with HOME set.
    result = subprocess.run(
        [sys.executable, "-B", *runner, *args],
        cwd=home.parent / "Desk",
        env={
            "HOME": str(home),
            "PYTHONPATH": os.pathsep.join((str(ROOT / "src"), str(ROOT))),
            "LINEAR_API_KEY": "fixture",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (result.stderr, result.stdout)
    return result.stdout


def test_sample_cli_waits_for_completion(sample_home: Path) -> None:
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        _run(sample_home, "config", "show", "--json")
    run.assert_called_once()
    assert run.call_args.kwargs.get("timeout") is None


def test_sample_cli_reports_failures(sample_home: Path) -> None:
    with pytest.raises(AssertionError, match="config key git_workers"):
        _run(sample_home, "config", "set", "git_workers", "0")


@pytest.mark.parametrize("key", ["repos_dir", "reports_dir", "config_dir"])
def test_sample_absolute_override(sample_home: Path, key: str) -> None:
    path = sample_home / ".ascend" / "config.yaml"
    # Uncomment just this setting, leaving its value and any inline comment intact.
    setting = rf"""^[ \t]*#[ \t]*(["']?{key}["']? *:)"""
    edited, count = re.subn(setting, r"\1", path.read_text(), count=1, flags=re.MULTILINE)
    assert count == 1, f"No commented example for {key}"
    path.write_text(edited)
    config = json.loads(_run(sample_home, "config", "show", "--json"))
    assert config[key] == yaml.safe_load(edited)[key]
    assert Path(config[key]).is_absolute()


def test_config_show_uses_home_repos(sample_home: Path) -> None:
    config = json.loads(_run(sample_home, "config", "show", "--json"))
    assert config["repos_dir"] == str(sample_home / "ascend-data" / "repos")


def test_doctor_finds_home_repos(sample_home: Path) -> None:
    repos = sample_home / "ascend-data" / "repos"
    repos.mkdir(parents=True)
    _run(sample_home, "init")
    report = json.loads(_run(sample_home, "doctor", "--json"))
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["Repos directory"]["status"] == "ok"
    assert checks["Repos directory"]["detail"] == str(repos)


def test_config_set_preserves_home_config_dir(sample_home: Path) -> None:
    _run(sample_home, "config", "set", "git_workers", "3")
    config = json.loads(_run(sample_home, "config", "show", "--json"))
    assert config["git_workers"] == 3
    assert config["config_dir"] == str(sample_home / "ascend-data" / "config")


@pytest.fixture
def report_home(sample_home: Path) -> Path:
    _run(sample_home, "init")
    _run(sample_home, "config", "set", "linear_team_id", "KITE")
    _run(sample_home, "report", "stale", "--save", runner=("-c", RUN_STALE))
    return sample_home


def test_stale_report_saved_under_home(report_home: Path) -> None:
    reports = report_home / "ascend-data" / "reports"
    saved = reports / "2031-04" / "project" / "2031-04-08_stale_tickets.md"
    assert saved.is_file()
    assert "No stale high-priority tickets found." in saved.read_text()


def test_stale_report_creates_no_literal_tilde(report_home: Path) -> None:
    assert not (report_home.parent / "Desk" / "~").exists()

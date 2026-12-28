import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

SUPPORT = Path(__file__).resolve().parent
START = datetime(2026, 12, 4, 18, tzinfo=UTC)  # Friday noon in Chicago
HOUR = timedelta(hours=1)
DAY = 24 * HOUR


class Workspace:
    def __init__(self, home: Path, configured: bool = False):
        self.home = home
        self.db = home / ".ascend" / "ascend.db"
        self.db.parent.mkdir(parents=True)
        self.pulls = []
        self.now = START
        self.repo = home / "repos" / "orbit"
        self.repo.mkdir(parents=True)
        config = dict(timezone="America/Chicago", repos_dir=str(self.repo.parent),
                      github_org="quartz-lab", default_lookback_hours=12,
                      linear_team_ids=["orbit-id"] if configured else [],
                      slack_channels=["orbit"] if configured else [])
        (self.db.parent / "config.yaml").write_text(json.dumps(config))
        programs = home / "bin"
        programs.mkdir()
        git = shutil.which("git")
        assert git
        (programs / "git").symlink_to(git)
        gh = programs / "gh"
        gh.write_text("#!/bin/sh\nexec \"$PYTHON\" -I \"$GH_SCRIPT\" \"$@\"\n")
        gh.chmod(0o755)
        self.settings = dict(HOME=str(home), TZ="UTC", PATH=str(programs) + os.pathsep + os.defpath,
                             GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
                             PYTHON=sys.executable, GH_SCRIPT=str(SUPPORT / "gh.py"))
        if configured:
            self.settings.update(LINEAR_API_KEY="fixture", SLACK_BOT_TOKEN="fixture")
        self.git("init", "-q")
        self.commit(START - 30 * DAY)
        self.run("init")
        self.add("quillbot")

    def git(self, *args: str, **extra: str) -> None:
        subprocess.run(["git", *args], cwd=self.repo, env=self.settings | extra,
                       check=True, capture_output=True, timeout=10)

    def commit(self, when: datetime) -> None:
        self.git("-c", "user.name=Quillbot", "-c", "user.email=quillbot@example.invalid",
                 "commit", "--allow-empty", "-qm", "orbit change",
                 GIT_AUTHOR_DATE=when.isoformat(), GIT_COMMITTER_DATE=when.isoformat())

    def add(self, handle: str) -> None:
        self.run("roster-add", handle, "--github", handle, "--email", handle + "@example.invalid")

    def pull(self, at: datetime, author: str = "quillbot", opened: bool = False) -> None:
        number = len(self.pulls) + 1
        stamp = at.isoformat().replace("+00:00", "Z")
        created = (at - HOUR).isoformat().replace("+00:00", "Z")
        self.pulls.append(dict(number=number, title=f"Orbit {number}", author={"login": author},
                               state="OPEN" if opened else "MERGED", updatedAt=stamp,
                               createdAt=stamp if opened else created,
                               mergedAt=None if opened else stamp, closedAt=None if opened else stamp,
                               latestReviews=[], reviewDecision="", mergedBy=None if opened else
                               {"login": "orbitbot"}, url=f"https://example.invalid/pull/{number}"))

    def invoke(self, *args: str) -> subprocess.CompletedProcess:
        (self.home / "pulls.json").write_text(json.dumps(self.pulls))
        return subprocess.run([sys.executable, "-I", str(SUPPORT / "runner.py"), *args],
                              cwd=self.home, text=True, capture_output=True, timeout=60,
                              env=self.settings | {"RUN_AT": self.now.isoformat()})

    def run(self, *args: str) -> str:
        result = self.invoke(*args)
        assert result.returncode == 0, (result.stderr, result.stdout)
        return result.stdout

    def data(self, *args: str) -> Any:
        return json.loads(self.run(*args, "--json"))

    def sql(self, statement: str) -> list[tuple]:
        with closing(sqlite3.connect(self.db)) as db, db:
            return db.execute(statement).fetchall()

    def rows(self) -> list[tuple]:
        return self.sql("SELECT * FROM performance_snapshots ORDER BY id")


def utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    assert dt.utcoffset() == timedelta(0)
    return dt


def source(info: dict, status: str, start: datetime, end: datetime,
           mark: datetime | None, moved: bool) -> None:
    assert info["status"] == status, info
    assert utc(info["window"]["since"]) == start
    assert utc(info["window"]["until"]) == end
    assert (utc(info["watermark"]) if info["watermark"] is not None else None) == mark
    assert info["watermark_moved"] is moved
    assert info["reason"] is None or isinstance(info["reason"], str)

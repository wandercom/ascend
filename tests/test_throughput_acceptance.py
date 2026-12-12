"""Independent acceptance tests for Ascend engineering-day PR throughput and freshness.

Authority: Normative (TESTING.md T3, H1-H4).
Oracle provenance: Direct and Derived solely from task.txt, ANALYSIS_STANDARD.md,
and the Validator's source-free public contract (cdb8b50a0b02e2c1, 04561a12bc303bf4,
463e486c28f885c3). No implementation or Coder-authored tests were read (T1, T41).

Strategy (TESTING.md T5):
```yaml
- id: INV-1
  invariant: >-
    Default report-analysis without throughput config/refresh preserves existing
    report structure/metrics/order, marks throughput unavailable with null rates,
    makes no live gh calls, and leaves real and isolated non-audit DB content unchanged
    while permitting existing audit appends in isolated HOME.
  cites: task.txt#L2-L3; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4; validator@463e486c28f885c3
  oracle: direct
  kind: behavior
  fidelity: real CLI subprocess against isolated synthetic HOME + outer canary DB
  falsifier: >-
    CLI mutates outer DB or isolated non-audit DB tables, drops existing profile keys,
    reports 0.0 instead of null/unavailable without refresh, or alters existing metrics/order.
  class: Critical

- id: INV-2
  invariant: >-
    Coding-day and all-nonempty-day metrics consistently filter numerators with
    denominators across configurable thresholds, include single-PR days in total
    functional_prs and active_days, and deduplicate by immutable PR id rather than title.
  cites: task.txt#L4; validator@cdb8b50a0b02e2c1
  oracle: derived
  kind: behavior
  fidelity: real CLI subprocess + synthetic --event-source JSON
  falsifier: >-
    Single-PR days leak into qualifying_prs numerator, mean/median swap, threshold
    uses > instead of >=, or distinct PR IDs sharing a title are collapsed.
  class: Critical

- id: INV-3
  invariant: >-
    PR classification counts only positive runtime/source/config changes (including
    mixed source+tests and authored drafts), excludes docs/tests-only, release/deps-only,
    and mechanical rollouts, and surfaces missing/unknown changed-file metadata as ambiguous.
  cites: task.txt#L4; ANALYSIS_STANDARD.md#Gate-1; validator@cdb8b50a0b02e2c1; validator@463e486c28f885c3
  oracle: direct
  kind: behavior
  fidelity: real CLI subprocess + synthetic --event-source JSON
  falsifier: >-
    Unknown/null changed_files silently counted as functional or dropped from
    classification_counts, mechanical rollout counted as functional, or mixed PR rejected.
  class: Critical

- id: INV-4
  invariant: >-
    Completed day windows, event bucketing, partial current day exclusion, and UTC
    coverage validation respect the requested IANA timezone across DST transitions.
  cites: task.txt#L4,L6; validator@cdb8b50a0b02e2c1
  oracle: derived
  kind: boundary
  fidelity: real CLI subprocess across America/New_York 2026-03-08 DST transition
  falsifier: >-
    UTC midnight bucketing splits same-local-day PRs, partial current day PR is included,
    fixed 24h*N lookback drifts by 1h across DST, or UTC-midnight truncated coverage passes.
  class: Critical

- id: INV-5
  invariant: >-
    Scheduled-workday rate uses explicit tenure bounds, holidays, and dated PTO on a
    Mon-Fri schedule without inferring PTO from weekday inactivity; off-schedule
    (weekend/PTO/holiday) PRs stay out of scheduled numerator/denominator while entering
    coding-day stats; calendar gaps suppress only mean_per_scheduled_workday and disclose
    via calendar_status (or coverage) independent of PR source coverage.
  cites: task.txt#L5; ANALYSIS_STANDARD.md#0.4,1.5-Gate-6; validator@cdb8b50a0b02e2c1; validator@463e486c28f885c3
  oracle: derived
  kind: behavior
  fidelity: real CLI subprocess across multi-engineer cohort with ramp, end-date, PTO, and gaps
  falsifier: >-
    Inactive weekday reduces scheduled_days, leave/weekend PR inflates scheduled rate,
    employed_until is exclusive, or calendar gap suppresses coding-day rates / omits disclosure.
  class: Critical

- id: INV-6
  invariant: >-
    Complete zero-PR coverage yields observed zero scheduled rate and null zero-denominator
    coding/active rates, whereas partial/failed coverage yields incomplete status,
    null rates (never 0.0), and suppresses comparative throughput standing.
  cites: task.txt#L3,L6; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4
  oracle: direct
  kind: forcing
  fidelity: real CLI subprocess with complete-empty, partial, failed, and full peers
  falsifier: >-
    Incomplete coverage emits 0.0 scheduled rate or status=="complete", or assigns
    throughput standing to an incomplete-coverage engineer.
  class: Critical

- id: INV-7
  invariant: >-
    Stateless file-driven freshness transitions: stale evidence alone at a newer --as-of
    yields incomplete status and null rates, whereas supplying prior and current complete
    overlapping receipt intervals with matching duplicated records in one input file
    stitches unknown to complete and counts overlapping PRs idempotently once.
  cites: task.txt#L3; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4; validator@463e486c28f885c3
  oracle: law
  kind: sequence
  fidelity: real CLI subprocess across stateless file-driven window transitions
  falsifier: >-
    Stale receipt renders status=="complete" at newer --as-of, or overlapping receipts
    fail to stitch or double-count duplicated PR events across the overlap.
  class: Critical

- id: INV-8
  invariant: >-
    Explicit identity aliases attribute PRs across configured allowed repositories only,
    require complete coverage across aliases, never ingest private/unconfigured repo work,
    and never attribute unknown authors to roster engineers.
  cites: task.txt#L2,L5-L6; ANALYSIS_STANDARD.md#4; validator@cdb8b50a0b02e2c1
  oracle: direct
  kind: adversarial
  fidelity: real CLI subprocess with primary+alias logins, private repo events, and stranger PRs
  falsifier: >-
    Private repo PR by an alias enters functional_prs, alias PR on allowed repo is missed,
    or alias coverage failure still yields status=="complete".
  class: Critical

- id: INV-9
  invariant: >-
    Across varied schedules and thresholds, CLI output matches an independent pure
    reference model and satisfies PR conservation, threshold monotonicity, and
    permutation/duplication idempotence.
  cites: task.txt#L3-L5; TESTING.md#T8,T12; validator@cdb8b50a0b02e2c1
  oracle: model
  kind: property
  fidelity: real CLI subprocess verified against independent reference calculation
  falsifier: >-
    scheduled + off_schedule != functional_prs, raising threshold increases qualifying_days,
    or reordering/duplicating source records changes reported metrics.
  class: Critical
```
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
from typing import Any
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SQLITE_MAGIC = b"SQLite format 3\x00"

REQUIRED_PROFILE_KEYS = {
    "member",
    "level",
    "tenure_weeks",
    "has_data",
    "cohort",
    "metrics",
    "frameworks",
}

REQUIRED_THROUGHPUT_KEYS = {
    "status",
    "qualifying_days",
    "qualifying_prs",
    "mean_per_coding_day",
    "median_per_coding_day",
    "active_days",
    "functional_prs",
    "mean_per_active_day",
    "scheduled_days",
    "scheduled_functional_prs",
    "mean_per_scheduled_workday",
    "off_schedule_functional_prs",
    "coverage",
    "classification_counts",
}

RATE_KEYS = (
    "mean_per_coding_day",
    "median_per_coding_day",
    "mean_per_active_day",
    "mean_per_scheduled_workday",
)

COMPLETE_STATUS_TOKENS = frozenset({"complete", "covered", "ok", "valid", "full"})

FORBIDDEN_VERDICT_SUBSTRINGS = (
    "burnout",
    "coaster",
    "slacking",
    "mental_state",
    "morale",
    "throughput_score",
    "productivity_score",
)


@dataclass(frozen=True)
class RosterAddSpec:
    """Discovered public CLI flag layout for `ascend roster-add`."""

    python_exe: str
    positionals: tuple[str, ...]
    long_opts: frozenset[str]
    needs_init: bool = False


_CACHED_CLI_SPEC: RosterAddSpec | None = None


def _shebang_python(script_path: str | None) -> str | None:
    if not script_path:
        return None
    with open(script_path, "rb") as handle:
        first_line = handle.readline().decode("utf-8", errors="replace").strip()
    if not first_line.startswith("#!"):
        return None
    parts = first_line[2:].strip().split()
    exe = parts[-1] if parts else ""
    return exe if exe and Path(exe).is_file() else None


def _candidate_python_executables() -> list[str]:
    candidates = [sys.executable]
    venv_python = str(REPO_ROOT / ".venv" / "bin" / "python")
    if Path(venv_python).is_file() and venv_python not in candidates:
        candidates.append(venv_python)
    shebang_exe = _shebang_python(shutil.which("ascend"))
    if shebang_exe and shebang_exe not in candidates:
        candidates.append(shebang_exe)
    return candidates


def _select_python_executable(env: dict[str, str]) -> str:
    """Select an interpreter capable of running `python -m ascend.cli` against src/."""
    last_err = ""
    for exe in _candidate_python_executables():
        proc = subprocess.run(
            [exe, "-m", "ascend.cli", "--help"],
            env=env,
            cwd=str(REPO_ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode == 0:
            return exe
        last_err = f"{exe} exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
    pytest.fail(f"Cannot execute `python -m ascend.cli --help` in workspace: {last_err}")


def _parse_argparse_help(help_text: str) -> tuple[tuple[str, ...], frozenset[str]]:
    """Extract positional argument names and long option flags from argparse --help."""
    clean_text = re.sub(r"\x1b\[[0-9;]*m", "", help_text)
    long_opts = frozenset(re.findall(r"--[a-z0-9][a-z0-9-]*", clean_text))
    positionals: list[str] = []
    in_positionals = False
    for raw_line in clean_text.splitlines():
        stripped = raw_line.strip()
        if stripped.lower().startswith("positional arguments:"):
            in_positionals = True
            continue
        if in_positionals:
            if not stripped:
                continue
            if not raw_line.startswith(" "):
                in_positionals = False
                continue
            match = re.match(r"^  <?([A-Za-z0-9][A-Za-z0-9_-]*)>?(?:\s{2,}|\s*$)", raw_line)
            if match and not match.group(1).startswith("-"):
                positionals.append(match.group(1))
    return tuple(positionals), long_opts


def _discover_cli_spec(env: dict[str, str]) -> RosterAddSpec:
    """Discover public `roster-add` CLI flags once per test process."""
    global _CACHED_CLI_SPEC
    if _CACHED_CLI_SPEC is not None:
        return _CACHED_CLI_SPEC

    python_exe = _select_python_executable(env)
    top_help = subprocess.run(
        [python_exe, "-m", "ascend.cli", "--help"],
        env=env,
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert top_help.returncode == 0, top_help.stderr

    roster_help = subprocess.run(
        [python_exe, "-m", "ascend.cli", "roster-add", "--help"],
        env=env,
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert roster_help.returncode == 0, roster_help.stderr
    positionals, long_opts = _parse_argparse_help(roster_help.stdout)
    has_init = "init" in re.findall(r"\b[a-z][a-z0-9-]*\b", top_help.stdout)
    _CACHED_CLI_SPEC = RosterAddSpec(
        python_exe=python_exe,
        positionals=positionals,
        long_opts=long_opts,
        needs_init=has_init,
    )
    return _CACHED_CLI_SPEC


@dataclass(frozen=True)
class SyntheticMember:
    """Synthetic engineer definition (no real usernames or organizations)."""

    name: str
    github: str
    email: str = ""
    level: str = "Senior"
    title: str = "Senior Software Engineer"
    team: str = ""

    def resolved_email(self) -> str:
        return self.email or f"{self.github}@example.invalid"


def _read_non_audit_sqlite_tables(db_path: Path) -> dict[str, Any]:
    """Snapshot schema and row contents of all non-audit SQLite application tables."""
    tables: dict[str, Any] = {}
    uri = f"file:{db_path}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        for table_name, create_sql in rows:
            if table_name.startswith("sqlite_") or "audit" in table_name.lower():
                continue
            table_rows = conn.execute(f'SELECT * FROM "{table_name}"').fetchall()
            tables[table_name] = {"sql": create_sql, "rows": table_rows}
    return tables


def _is_audit_or_sqlite_sidecar(rel_path: str) -> bool:
    low = rel_path.lower()
    return (
        "audit" in low
        or low.endswith((".log", ".jsonl", "-wal", "-shm", "-journal"))
    )


@dataclass
class AscendWorkspace:
    """Isolated disposable HOME and synthetic fixture builder for CLI tests (T35)."""

    root: Path
    home_dir: Path = field(init=False)
    fixtures_dir: Path = field(init=False)
    tripwire_bin: Path = field(init=False)
    gh_tripwire_log: Path = field(init=False)
    outer_canary_db: Path = field(init=False)
    outer_canary_sha256: str = field(init=False)

    def __post_init__(self) -> None:
        self.home_dir = self.root / "isolated_home"
        self.fixtures_dir = self.root / "fixtures"
        self.tripwire_bin = self.root / "tripwire_bin"
        self.gh_tripwire_log = self.root / "gh_tripwire_invocations.log"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.fixtures_dir.mkdir(parents=True, exist_ok=True)
        self.tripwire_bin.mkdir(parents=True, exist_ok=True)

        gh_script = self.tripwire_bin / "gh"
        gh_script.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{self.gh_tripwire_log}"\n'
            'echo "Blocked live gh invocation in synthetic test" >&2\n'
            "exit 97\n",
            encoding="utf-8",
        )
        gh_script.chmod(0o755)

        outer_home = self.root / "simulated_live_home" / ".ascend"
        outer_home.mkdir(parents=True, exist_ok=True)
        self.outer_canary_db = outer_home / "ascend.db"
        canary_bytes = b"SIMULATED-LIVE-ASCEND-DB-DO-NOT-MUTATE\n"
        self.outer_canary_db.write_bytes(canary_bytes)
        self.outer_canary_sha256 = hashlib.sha256(canary_bytes).hexdigest()

    def build_env(self) -> dict[str, str]:
        """Construct minimal deterministic subprocess environment without ambient secrets."""
        sys_path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        py_entries = [str(REPO_ROOT / "src")]
        if os.environ.get("PYTHONPATH"):
            py_entries.append(os.environ["PYTHONPATH"])
        return {
            "HOME": str(self.home_dir),
            "USERPROFILE": str(self.home_dir),
            "XDG_CONFIG_HOME": str(self.home_dir / ".config"),
            "XDG_DATA_HOME": str(self.home_dir / ".local" / "share"),
            "XDG_CACHE_HOME": str(self.home_dir / ".cache"),
            "TMPDIR": str(self.root),
            "PATH": f"{self.tripwire_bin}{os.pathsep}{sys_path}",
            "PYTHONPATH": os.pathsep.join(py_entries),
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "NO_COLOR": "1",
        }

    def run_cli(self, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Execute `python -m ascend.cli <args>` in isolated HOME."""
        env = self.build_env()
        spec = _discover_cli_spec(env)
        proc = subprocess.run(
            [spec.python_exe, "-m", "ascend.cli", *args],
            env=env,
            cwd=str(self.root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if check and proc.returncode != 0:
            pytest.fail(
                f"CLI command failed ({proc.returncode}): ascend {' '.join(args)}\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return proc

    def seed_members(self, *members: SyntheticMember) -> None:
        for member in members:
            self.add_member(member)

    def add_member(self, member: SyntheticMember) -> None:
        """Register a synthetic engineer via public `ascend roster-add`."""
        spec = _discover_cli_spec(self.build_env())
        argv = self._build_roster_add_args(spec, member)
        proc = self.run_cli(["roster-add", *argv], check=False)
        if proc.returncode != 0 and spec.needs_init:
            if self.run_cli(["init", "--help"], check=False).returncode == 0:
                self.run_cli(["init"], check=False)
                proc = self.run_cli(["roster-add", *argv], check=False)
        if proc.returncode != 0:
            pytest.fail(
                f"`ascend roster-add` failed for {member.name} ({proc.returncode}):\n"
                f"ARGS: {argv}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )

    @staticmethod
    def _match_positional_member_field(
        pos_token: str, member: SyntheticMember
    ) -> tuple[str, str] | None:
        low = pos_token.lower()
        is_member_name = ("name" in low and "github" not in low and "user" not in low) or (
            low in {"member", "engineer", "person"}
        )
        if is_member_name:
            return ("name", member.name)
        if "github" in low or low in {"login", "username", "handle"}:
            return ("github", member.github)
        exact_or_substr = (
            ("email", ("email",), member.resolved_email()),
            ("level", ("level", "band"), member.level),
            ("title", ("title",), member.title),
            ("team", ("team", "cohort"), member.team),
        )
        for key, needles, val in exact_or_substr:
            if any(n in low for n in needles):
                return (key, val)
        return None

    @classmethod
    def _build_roster_add_args(cls, spec: RosterAddSpec, member: SyntheticMember) -> list[str]:
        args: list[str] = []
        consumed: set[str] = set()

        for pos in spec.positionals:
            matched = cls._match_positional_member_field(pos, member)
            if matched is not None:
                key, val = matched
                args.append(val)
                consumed.add(key)

        option_candidates: list[tuple[str, tuple[str, ...], str]] = [
            ("name", ("--name", "--member-name"), member.name),
            (
                "github",
                (
                    "--github",
                    "--github-login",
                    "--github-username",
                    "--github-user",
                    "--login",
                    "--gh",
                ),
                member.github,
            ),
            ("email", ("--email", "--linear-email"), member.resolved_email()),
            ("level", ("--level", "--band"), member.level),
            ("title", ("--title",), member.title),
            ("team", ("--team", "--squad"), member.team),
        ]
        for field_key, flags, value in option_candidates:
            if field_key in consumed or not value:
                continue
            chosen_flag = next((flag for flag in flags if flag in spec.long_opts), None)
            if chosen_flag is not None:
                args.extend([chosen_flag, value])
                consumed.add(field_key)
        return args

    def write_json(self, filename: str, payload: dict[str, Any]) -> Path:
        path = self.fixtures_dir / filename
        path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        return path

    def write_throughput_config(
        self,
        repositories: list[str],
        identities: list[str] | dict[str, list[str]],
        calendars: dict[str, dict[str, Any]],
        *,
        filename: str = "tp_cfg.json",
    ) -> Path:
        id_map = (
            {login: [login] for login in identities}
            if isinstance(identities, list)
            else identities
        )
        return self.write_json(
            filename,
            {"repositories": repositories, "identities": id_map, "calendars": calendars},
        )

    def write_event_source(
        self,
        events: list[dict[str, Any]],
        coverage: list[dict[str, str]],
        *,
        filename: str = "events.json",
    ) -> Path:
        return self.write_json(filename, {"events": events, "coverage": coverage})

    def run_report_json(self, extra_args: list[str] | None = None) -> dict[str, Any]:
        """Run `ascend report-analysis ... --json` and parse the JSON payload."""
        cmd = ["report-analysis", *(extra_args or []), "--json"]
        proc = self.run_cli(cmd, check=True)
        assert not self.gh_tripwire_log.exists(), (
            f"Unexpected live `gh` invocation(s): {self.gh_tripwire_log.read_text(encoding='utf-8')}"
        )
        assert (
            hashlib.sha256(self.outer_canary_db.read_bytes()).hexdigest()
            == self.outer_canary_sha256
        ), "Simulated live outer database was mutated"
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            pytest.fail(
                f"`ascend {' '.join(cmd)}` did not emit valid JSON: {exc}\nSTDOUT:\n{proc.stdout}"
            )
        assert isinstance(payload, dict), f"Expected top-level JSON object, got {type(payload)}"
        return payload

    def run_throughput(
        self,
        *,
        days: int,
        as_of: str,
        cfg: Path,
        src: Path | None = None,
        tz: str = "UTC",
        threshold: int | None = None,
        refresh: bool = True,
    ) -> dict[str, Any]:
        """Concise runner for `ascend report-analysis` with throughput flags."""
        args: list[str] = []
        if refresh:
            args.append("--refresh")
        args.extend(["--days", str(days), "--timezone", tz, "--as-of", as_of])
        if threshold is not None:
            args.extend(["--threshold", str(threshold)])
        args.extend(["--throughput-config", str(cfg)])
        if src is not None:
            args.extend(["--event-source", str(src)])
        return self.run_report_json(args)

    def snapshot_database_content(self) -> dict[str, Any]:
        """Snapshot isolated `~/.ascend` database/config state, ignoring audit logs/tables."""
        ascend_dir = self.home_dir / ".ascend"
        if not ascend_dir.exists():
            return {}
        state: dict[str, Any] = {}
        for path in sorted(ascend_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = str(path.relative_to(ascend_dir))
            if _is_audit_or_sqlite_sidecar(rel):
                continue
            raw = path.read_bytes()
            if raw.startswith(SQLITE_MAGIC):
                state[rel] = _read_non_audit_sqlite_tables(path)
            else:
                state[rel] = hashlib.sha256(raw).hexdigest()
        return state


def _calendar(
    covered_from: str = "2026-01-01",
    covered_until: str = "2026-12-31",
    *,
    employed_from: str = "2025-01-01",
    employed_until: str | None = None,
    pto_dates: list[str] | None = None,
    holiday_dates: list[str] | None = None,
) -> dict[str, Any]:
    cal: dict[str, Any] = {
        "employed_from": employed_from,
        "covered_from": covered_from,
        "covered_until": covered_until,
        "pto_dates": list(pto_dates or []),
        "holiday_dates": list(holiday_dates or []),
    }
    if employed_until is not None:
        cal["employed_until"] = employed_until
    return cal


def _member_name_of(profile: dict[str, Any]) -> str:
    raw = profile.get("member")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for key in ("name", "full_name", "display_name", "member"):
            if isinstance(raw.get(key), str):
                return raw[key]
    pytest.fail(f"Could not extract member name from profile['member']: {raw!r}")


def _find_profile(report: dict[str, Any], member_name: str) -> dict[str, Any]:
    assert "period" in report and "note" in report, f"Missing top-level keys in {list(report)}"
    engineers = report.get("engineers")
    assert isinstance(engineers, list), f"Expected top-level 'engineers' list, got {type(engineers)}"
    matches = [prof for prof in engineers if _member_name_of(prof) == member_name]
    assert len(matches) == 1, (
        f"Expected 1 profile for {member_name!r}, found {len(matches)} "
        f"among {[_member_name_of(p) for p in engineers]}"
    )
    profile = matches[0]
    missing_keys = REQUIRED_PROFILE_KEYS - set(profile.keys())
    assert not missing_keys, f"Profile {member_name!r} missing preserved keys: {sorted(missing_keys)}"
    return profile


def _get_throughput(profile: dict[str, Any]) -> dict[str, Any]:
    assert "throughput" in profile, f"Missing 'throughput' on profile: {list(profile.keys())}"
    tp = profile["throughput"]
    assert isinstance(tp, dict), f"Expected dict for profile['throughput'], got {type(tp)}"
    missing = REQUIRED_THROUGHPUT_KEYS - set(tp.keys())
    assert not missing, f"profile['throughput'] missing contracted keys: {sorted(missing)}"
    assert tp["status"] in {"complete", "incomplete", "unavailable"}
    return tp


def _classification_bucket(counts: dict[str, Any], needle: str) -> int:
    assert isinstance(counts, dict), f"Expected classification_counts dict, got {counts!r}"
    total = 0
    for key, val in counts.items():
        assert isinstance(val, int) and not isinstance(val, bool) and val >= 0
        if needle in key.lower():
            total += val
    return total


def _string_indicates_gap(text: str, gap_tokens: tuple[str, ...]) -> bool:
    low = text.strip().lower()
    if low in gap_tokens:
        return True
    for tok in gap_tokens:
        if re.search(rf"\b{re.escape(tok)}s?\b", low) and not re.search(
            rf"\b(?:no|0|zero|none)\s+{re.escape(tok)}s?\b", low
        ):
            return True
    return False


def _bool_indicates_gap(flag: bool, key_low: str) -> bool:
    neg_keys = (
        "incomplete",
        "uncovered",
        "unavailable",
        "invalid",
        "missing",
        "gap",
        "stale",
        "partial",
        "failed",
        "truncated",
    )
    pos_keys = ("complete", "covered", "available", "valid", "ok", "fresh", "eligible")
    if any(neg in key_low for neg in neg_keys):
        return flag is True
    if any(pos in key_low for pos in pos_keys):
        return flag is False
    return False


def _scalar_indicates_gap(node: Any, key_low: str, gap_tokens: tuple[str, ...]) -> bool:
    if isinstance(node, str):
        return _string_indicates_gap(node, gap_tokens)
    if isinstance(node, bool):
        return _bool_indicates_gap(node, key_low)
    if isinstance(node, (int, float)):
        neg_count_keys = ("missing", "gap", "uncovered", "failed", "partial")
        return node > 0 and any(neg in key_low for neg in neg_count_keys)
    if node is None:
        return "calendar" in key_low or "tenure" in key_low
    return False


def _coverage_discloses_gap(coverage_obj: Any) -> bool:
    """Return True iff a coverage structure visibly discloses an incomplete/missing gap."""
    gap_tokens = (
        "incomplete",
        "partial",
        "failed",
        "missing",
        "uncovered",
        "stale",
        "truncated",
        "gap",
        "unavailable",
        "unknown",
        "unverified",
        "insufficient",
    )
    neg_list_keys = ("missing", "gap", "uncovered", "disclos", "issue", "warning")

    def _walk(node: Any, parent_key: str = "") -> bool:
        key_low = parent_key.lower()
        if isinstance(node, list):
            has_named_gap = bool(node) and any(neg in key_low for neg in neg_list_keys)
            return has_named_gap or any(_walk(item, parent_key) for item in node)
        if isinstance(node, dict):
            return any(_walk(val, str(key)) for key, val in node.items())
        return _scalar_indicates_gap(node, key_low, gap_tokens)

    return _walk(coverage_obj)


def _throughput_discloses_calendar_gap(tp: dict[str, Any]) -> bool:
    """Return True iff calendar/tenure gap is disclosed via calendar_status or coverage."""
    if "calendar_status" in tp:
        cal_status = tp["calendar_status"]
        if cal_status is None or cal_status is False:
            return True
        if isinstance(cal_status, str):
            return cal_status.strip().lower() not in COMPLETE_STATUS_TOKENS
        return _coverage_discloses_gap(cal_status)
    for key, val in tp.items():
        if "calendar" in key.lower() and _coverage_discloses_gap({key: val}):
            return True
    return _coverage_discloses_gap(tp.get("coverage"))


def _assert_no_verdict_or_mental_state_labels(payload: Any) -> None:
    serialized = json.dumps(payload, sort_keys=True).lower()
    for forbidden in FORBIDDEN_VERDICT_SUBSTRINGS:
        assert forbidden not in serialized, f"Forbidden verdict token {forbidden!r} in output"


def _make_full_coverage(
    logins: list[str],
    repositories: list[str],
    from_utc: str,
    until_utc: str,
    *,
    status: str = "complete",
) -> list[dict[str, str]]:
    return [
        {
            "login": login,
            "repository": repo,
            "from": from_utc,
            "until": until_utc,
            "status": status,
        }
        for login in logins
        for repo in repositories
    ]


def _pr_event(
    pr_id: str,
    *,
    author: str,
    repository: str,
    created_at: str,
    title: str = "Implement domain logic",
    changed_files: list[str] | None = None,
    include_changed_files_key: bool = True,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": pr_id,
        "author": author,
        "repository": repository,
        "created_at": created_at,
        "title": title,
    }
    if include_changed_files_key:
        record["changed_files"] = (
            ["src/core/processor.py"] if changed_files is None else changed_files
        )
    return record


def _expand_daily_pr_plan(
    prefix: str, author: str, repository: str, plan: list[tuple[str, int]]
) -> list[dict[str, Any]]:
    return [
        _pr_event(
            f"{prefix}-{day_str}-{idx}",
            author=author,
            repository=repository,
            created_at=f"{day_str}T{10 + idx:02d}:00:00Z",
        )
        for day_str, count in plan
        for idx in range(count)
    ]


def _assert_rate_matches(
    observed: Any, expected: float | None, *, label: str, tol: float = 1e-9
) -> None:
    if expected is None:
        assert observed is None, f"Expected {label} to be None (null), got {observed!r}"
    else:
        assert isinstance(observed, (int, float)) and not isinstance(observed, bool), (
            f"Expected numeric rate for {label}, got {observed!r}"
        )
        assert float(observed) == pytest.approx(expected, abs=tol), (
            f"Mismatch for {label}: observed={observed!r}, expected={expected!r}"
        )


def _assert_null_rates(tp: dict[str, Any], *, context: str = "") -> None:
    for rate_key in RATE_KEYS:
        assert tp[rate_key] is None, f"Expected {rate_key} to be None ({context}), got {tp[rate_key]!r}"


# ---------------------------------------------------------------------------
# Independent Reference Model (TESTING.md T1 #3, T8)
# ---------------------------------------------------------------------------


def _is_reference_functional_event(
    ev: dict[str, Any], allowed_repos: set[str], aliases: set[str]
) -> bool:
    if ev["repository"] not in allowed_repos or ev["author"] not in aliases:
        return False
    files = ev.get("changed_files")
    return isinstance(files, list) and any(f.startswith("src/") for f in files)


def _bucket_reference_events(
    events: list[dict[str, Any]],
    window_dates: list[date],
    allowed_repos: set[str],
    aliases: set[str],
    tz: ZoneInfo,
) -> dict[date, int]:
    counts_by_day: dict[date, int] = {d: 0 for d in window_dates}
    seen_ids: set[str] = set()
    for ev in events:
        if ev["id"] in seen_ids or not _is_reference_functional_event(ev, allowed_repos, aliases):
            continue
        seen_ids.add(ev["id"])
        ev_date = datetime.fromisoformat(ev["created_at"]).astimezone(tz).date()
        if ev_date in counts_by_day:
            counts_by_day[ev_date] += 1
    return counts_by_day


def _is_reference_scheduled_day(
    day: date,
    employed_from: date,
    employed_until: date | None,
    pto_dates: set[date],
    holiday_dates: set[date],
) -> bool:
    if day < employed_from or (employed_until is not None and day > employed_until):
        return False
    return day.weekday() < 5 and (day not in pto_dates) and (day not in holiday_dates)


def _mean_or_none(numerator: int, denominator: int) -> float | None:
    return (numerator / denominator) if denominator > 0 else None


def _reference_throughput(
    *,
    events: list[dict[str, Any]],
    allowed_repos: set[str],
    aliases: set[str],
    as_of_iso: str,
    days: int,
    tz_name: str,
    threshold: int,
    employed_from: date,
    employed_until: date | None,
    pto_dates: set[date],
    holiday_dates: set[date],
) -> dict[str, Any]:
    """Slow, obvious reference calculation derived directly from the specification."""
    tz = ZoneInfo(tz_name)
    partial_today = datetime.fromisoformat(as_of_iso).astimezone(tz).date()
    window_dates = [partial_today - timedelta(days=offset) for offset in range(days, 0, -1)]
    counts_by_day = _bucket_reference_events(events, window_dates, allowed_repos, aliases, tz)

    functional_prs = sum(counts_by_day.values())
    active_days = sum(1 for cnt in counts_by_day.values() if cnt >= 1)
    qualifying_counts = sorted(cnt for cnt in counts_by_day.values() if cnt >= threshold)
    qualifying_days = len(qualifying_counts)
    qualifying_prs = sum(qualifying_counts)
    median_coding = float(statistics.median(qualifying_counts)) if qualifying_counts else None

    sched_flags = {
        d: _is_reference_scheduled_day(d, employed_from, employed_until, pto_dates, holiday_dates)
        for d in window_dates
    }
    scheduled_days = sum(1 for flag in sched_flags.values() if flag)
    scheduled_prs = sum(counts_by_day[d] for d, flag in sched_flags.items() if flag)
    off_schedule_prs = sum(counts_by_day[d] for d, flag in sched_flags.items() if not flag)

    return {
        "qualifying_days": qualifying_days,
        "qualifying_prs": qualifying_prs,
        "mean_per_coding_day": _mean_or_none(qualifying_prs, qualifying_days),
        "median_per_coding_day": median_coding,
        "active_days": active_days,
        "functional_prs": functional_prs,
        "mean_per_active_day": _mean_or_none(functional_prs, active_days),
        "scheduled_days": scheduled_days,
        "scheduled_functional_prs": scheduled_prs,
        "mean_per_scheduled_workday": _mean_or_none(scheduled_prs, scheduled_days),
        "off_schedule_functional_prs": off_schedule_prs,
    }


# ---------------------------------------------------------------------------
# Acceptance Tests
# ---------------------------------------------------------------------------


def test_default_invocation_preserves_report_and_protects_databases(tmp_path: Path) -> None:
    """INV-1: Preserve existing report fields/order and DB content; permit isolated audit append."""
    ws = AscendWorkspace(tmp_path)
    alpha = SyntheticMember(name="Engineer Alpha", github="eng-alpha", level="Senior")
    beta = SyntheticMember(name="Engineer Beta", github="eng-beta", level="Staff")
    ws.seed_members(alpha, beta)

    pre_db_state = ws.snapshot_database_content()
    baseline = ws.run_report_json()
    assert ws.snapshot_database_content() == pre_db_state, (
        "Default `report-analysis --json` mutated non-audit database/config content"
    )
    _assert_no_verdict_or_mental_state_labels(baseline)

    baseline_order = [_member_name_of(p) for p in baseline["engineers"]]
    for member in (alpha, beta):
        tp = _get_throughput(_find_profile(baseline, member.name))
        assert tp["status"] == "unavailable"
        _assert_null_rates(tp, context="unavailable default")

    repo = "acme-synth/core-service"
    logins = ["eng-alpha", "eng-beta"]
    tp_cfg = ws.write_throughput_config(
        [repo], logins, {login: _calendar("2026-04-01", "2026-04-30") for login in logins}
    )

    # Without `--refresh`, an uncovered window must not claim complete data.
    unrefreshed = ws.run_throughput(
        days=5, as_of="2026-04-11T12:00:00Z", cfg=tp_cfg, refresh=False
    )
    for member in (alpha, beta):
        tp_no_ref = _get_throughput(_find_profile(unrefreshed, member.name))
        assert tp_no_ref["status"] in {"unavailable", "incomplete"}
        _assert_null_rates(tp_no_ref, context="without --refresh")

    ev_src = ws.write_event_source(
        _expand_daily_pr_plan("a", "eng-alpha", repo, [("2026-04-07", 2)]),
        _make_full_coverage(logins, [repo], "2026-04-06T00:00:00Z", "2026-04-11T00:00:00Z"),
    )
    refreshed = ws.run_throughput(
        days=5, as_of="2026-04-11T12:00:00Z", cfg=tp_cfg, src=ev_src
    )
    _assert_no_verdict_or_mental_state_labels(refreshed)
    assert [_member_name_of(p) for p in refreshed["engineers"]] == baseline_order
    assert ws.snapshot_database_content() == pre_db_state, (
        "Stateless file-driven report mutated isolated non-audit database tables"
    )

    for member in (alpha, beta):
        base_prof = _find_profile(baseline, member.name)
        ref_prof = _find_profile(refreshed, member.name)
        for preserved_key in ("level", "cohort", "metrics", "frameworks"):
            assert ref_prof[preserved_key] == base_prof[preserved_key]

    alpha_tp = _get_throughput(_find_profile(refreshed, alpha.name))
    assert alpha_tp["status"] == "complete"
    assert alpha_tp["functional_prs"] == 2
    assert alpha_tp["qualifying_days"] == 1


def test_coding_day_and_active_day_math_thresholds_and_immutable_id_dedup(tmp_path: Path) -> None:
    """INV-2: Numerator/denominator alignment, thresholds, single-PR days, and ID-only dedup."""
    ws = AscendWorkspace(tmp_path)
    eng = SyntheticMember(name="Engineer Metrics", github="eng-metrics")
    ws.seed_members(eng)

    repo = "acme-synth/ledger"
    tp_cfg = ws.write_throughput_config(
        [repo], ["eng-metrics"], {"eng-metrics": _calendar("2026-04-01", "2026-04-30")}
    )

    events: list[dict[str, Any]] = [
        # Mon Apr 6: 2 distinct IDs with identical title -> both count (2)
        _pr_event("id-m1", author="eng-metrics", repository=repo, created_at="2026-04-06T09:00:00Z", title="Fix boundary validation"),
        _pr_event("id-m2", author="eng-metrics", repository=repo, created_at="2026-04-06T11:00:00Z", title="Fix boundary validation"),
        # Tue Apr 7: 3 distinct IDs + duplicate ID with edited title -> deduplicates to 3
        _pr_event("id-t1", author="eng-metrics", repository=repo, created_at="2026-04-07T09:00:00Z", title="WIP: add ledger journal"),
        _pr_event("id-t1", author="eng-metrics", repository=repo, created_at="2026-04-07T09:00:00Z", title="Add ledger journal"),
        _pr_event("id-t2", author="eng-metrics", repository=repo, created_at="2026-04-07T13:00:00Z", title="Add balance check"),
        _pr_event("id-t3", author="eng-metrics", repository=repo, created_at="2026-04-07T16:00:00Z", title="Wire settlement handler"),
        # Wed Apr 8: 7 PRs; Thu Apr 9: 1 PR; Fri Apr 10: 1 PR => daily counts [2, 3, 7, 1, 1]
        *_expand_daily_pr_plan("w", "eng-metrics", repo, [("2026-04-08", 7), ("2026-04-09", 1), ("2026-04-10", 1)]),
    ]
    ev_src = ws.write_event_source(
        events,
        _make_full_coverage(["eng-metrics"], [repo], "2026-04-06T00:00:00Z", "2026-04-13T00:00:00Z"),
    )

    # (threshold, expected_qual_days, expected_qual_prs, expected_coding_mean, expected_coding_median)
    threshold_verdicts: list[tuple[int | None, int, int, float | None, float | None]] = [
        (None, 3, 12, 4.0, 3.0),
        (3, 2, 10, 5.0, 5.0),
        (1, 5, 14, 2.8, 2.0),
        (10, 0, 0, None, None),
    ]
    for threshold, q_days, q_prs, c_mean, c_median in threshold_verdicts:
        rep = ws.run_throughput(
            days=7,
            as_of="2026-04-13T12:00:00Z",
            cfg=tp_cfg,
            src=ev_src,
            threshold=threshold,
        )
        tp = _get_throughput(_find_profile(rep, eng.name))
        assert tp["status"] == "complete"
        assert tp["functional_prs"] == 14
        assert tp["active_days"] == 5
        _assert_rate_matches(tp["mean_per_active_day"], 2.8, label=f"active_mean@t={threshold}")
        assert tp["qualifying_days"] == q_days
        assert tp["qualifying_prs"] == q_prs
        _assert_rate_matches(tp["mean_per_coding_day"], c_mean, label=f"coding_mean@t={threshold}")
        _assert_rate_matches(tp["median_per_coding_day"], c_median, label=f"coding_med@t={threshold}")
        assert tp["scheduled_days"] == 5
        assert tp["scheduled_functional_prs"] == 14
        assert tp["off_schedule_functional_prs"] == 0
        _assert_rate_matches(tp["mean_per_scheduled_workday"], 2.8, label="scheduled_mean")


def test_pr_classification_exclusions_mixed_changes_and_visible_ambiguous_cases(
    tmp_path: Path,
) -> None:
    """INV-3: Functional vs docs/tests/deps/release/mechanical-rollout exclusions and ambiguous metadata."""
    ws = AscendWorkspace(tmp_path)
    eng_clean = SyntheticMember(name="Engineer Classified", github="eng-class")
    eng_ambig = SyntheticMember(name="Engineer Ambiguous", github="eng-ambig")
    eng_rollout = SyntheticMember(name="Engineer Rollout", github="eng-rollout")
    ws.seed_members(eng_clean, eng_ambig, eng_rollout)

    repo = "acme-synth/payments"
    logins = ["eng-class", "eng-ambig", "eng-rollout"]
    tp_cfg = ws.write_throughput_config(
        [repo], logins, {login: _calendar("2026-04-01", "2026-04-30") for login in logins}
    )

    events: list[dict[str, Any]] = [
        _pr_event("cls-func-src", author="eng-class", repository=repo, created_at="2026-04-07T10:00:00Z", title="Add idempotent charge capture", changed_files=["src/payments/capture.py"]),
        _pr_event("cls-func-mixed", author="eng-class", repository=repo, created_at="2026-04-07T14:00:00Z", title="Draft: partial refund with regression test", changed_files=["src/payments/refund.py", "tests/test_refund.py", "docs/refunds.md"]),
        _pr_event("cls-func-cfg", author="eng-class", repository=repo, created_at="2026-04-08T11:00:00Z", title="Tune payment gateway timeout configuration", changed_files=["src/payments/gateway_config.py", "config/gateway_timeouts.yaml"]),
        _pr_event("cls-excl-docs", author="eng-class", repository=repo, created_at="2026-04-08T12:00:00Z", title="docs: clarify webhook runbook", changed_files=["README.md", "docs/webhooks.md"]),
        _pr_event("cls-excl-tests", author="eng-class", repository=repo, created_at="2026-04-08T13:00:00Z", title="test: add webhook unit tests", changed_files=["tests/test_webhooks.py", "tests/conftest.py"]),
        _pr_event("cls-excl-deps", author="eng-class", repository=repo, created_at="2026-04-08T15:00:00Z", title="chore(deps): bump httpx from 0.27.0 to 0.27.2", changed_files=["uv.lock", "requirements.txt"]),
        _pr_event("cls-excl-release", author="eng-class", repository=repo, created_at="2026-04-08T16:00:00Z", title="chore(release): v1.8.0", changed_files=["CHANGELOG.md", "VERSION"]),
        _pr_event("amb-func-1", author="eng-ambig", repository=repo, created_at="2026-04-07T10:00:00Z", changed_files=["src/payments/retry.py"]),
        _pr_event("amb-func-2", author="eng-ambig", repository=repo, created_at="2026-04-07T11:00:00Z", changed_files=["src/payments/client.py"]),
        {"id": "amb-null-files", "author": "eng-ambig", "repository": repo, "created_at": "2026-04-08T10:00:00Z", "title": "Update payment flow", "changed_files": None},
        _pr_event("amb-omitted-files", author="eng-ambig", repository=repo, created_at="2026-04-08T12:00:00Z", title="Adjust settlement batch", include_changed_files_key=False),
        _pr_event("amb-empty-files", author="eng-ambig", repository=repo, created_at="2026-04-08T14:00:00Z", title="Empty touch PR", changed_files=[]),
        _pr_event("roll-1", author="eng-rollout", repository=repo, created_at="2026-04-07T10:00:00Z", title="chore(rollout): mechanical rollout of generated schema stubs", changed_files=["generated/payment_schema.gen.py"]),
    ]
    ev_src = ws.write_event_source(
        events,
        _make_full_coverage(logins, [repo], "2026-04-06T00:00:00Z", "2026-04-11T00:00:00Z"),
    )
    rep = ws.run_throughput(days=5, as_of="2026-04-11T12:00:00Z", cfg=tp_cfg, src=ev_src)

    tp_clean = _get_throughput(_find_profile(rep, eng_clean.name))
    assert (tp_clean["status"], tp_clean["functional_prs"], tp_clean["qualifying_days"]) == ("complete", 3, 1)
    assert _classification_bucket(tp_clean["classification_counts"], "functional") == 3
    assert _classification_bucket(tp_clean["classification_counts"], "ambiguous") == 0
    assert sum(tp_clean["classification_counts"].values()) == 7

    tp_ambig = _get_throughput(_find_profile(rep, eng_ambig.name))
    assert (tp_ambig["status"], tp_ambig["functional_prs"], tp_ambig["qualifying_days"]) == ("complete", 2, 1)
    assert _classification_bucket(tp_ambig["classification_counts"], "functional") == 2
    assert _classification_bucket(tp_ambig["classification_counts"], "ambiguous") >= 2
    assert sum(tp_ambig["classification_counts"].values()) == 5

    # Mechanical rollout assertion preserved explicitly
    tp_roll = _get_throughput(_find_profile(rep, eng_rollout.name))
    assert (tp_roll["status"], tp_roll["functional_prs"], tp_roll["qualifying_days"]) == ("complete", 0, 0)
    assert _classification_bucket(tp_roll["classification_counts"], "functional") == 0
    assert sum(tp_roll["classification_counts"].values()) == 1


def test_timezone_dst_boundaries_and_partial_current_day_exclusion(tmp_path: Path) -> None:
    """INV-4: America/New_York 2026-03-08 DST transition, local day bucketing, and partial today."""
    ws = AscendWorkspace(tmp_path)
    eng = SyntheticMember(name="Engineer Timezone", github="eng-tz")
    eng_late_start = SyntheticMember(name="Engineer LateStartCov", github="eng-tz-start")
    ws.seed_members(eng, eng_late_start)

    repo = "acme-synth/scheduler"
    logins = ["eng-tz", "eng-tz-start"]
    tp_cfg = ws.write_throughput_config(
        [repo], logins, {login: _calendar("2026-03-01", "2026-03-31") for login in logins}
    )

    events = [
        _pr_event("tz-before-dst", author="eng-tz", repository=repo, created_at="2026-03-04T04:30:00Z"),  # Mar 3 23:30 EST (out)
        _pr_event("tz-mar4-early", author="eng-tz", repository=repo, created_at="2026-03-04T05:15:00Z"),  # Mar 4 00:15 EST (in)
        _pr_event("tz-mar9-pm", author="eng-tz", repository=repo, created_at="2026-03-09T15:00:00-04:00"),  # Mon Mar 9 EDT
        _pr_event("tz-mar9-late", author="eng-tz", repository=repo, created_at="2026-03-10T03:30:00Z"),  # Mon Mar 9 23:30 EDT
        _pr_event("tz-today-1", author="eng-tz", repository=repo, created_at="2026-03-11T09:00:00-04:00"),  # Partial Mar 11 (out)
        _pr_event("tz-today-2", author="eng-tz", repository=repo, created_at="2026-03-11T10:15:00-04:00"),  # Partial Mar 11 (out)
    ]

    truncated_src = ws.write_event_source(
        events,
        [
            *_make_full_coverage(["eng-tz"], [repo], "2026-03-04T05:00:00Z", "2026-03-11T00:00:00Z"),
            *_make_full_coverage(["eng-tz-start"], [repo], "2026-03-04T06:00:00Z", "2026-03-11T04:00:00Z"),
        ],
        filename="truncated.json",
    )
    rep_trunc = ws.run_throughput(
        days=7,
        as_of="2026-03-11T14:30:00-04:00",
        tz="America/New_York",
        cfg=tp_cfg,
        src=truncated_src,
    )
    for trunc_member in (eng, eng_late_start):
        tp_trunc = _get_throughput(_find_profile(rep_trunc, trunc_member.name))
        assert tp_trunc["status"] == "incomplete"
        _assert_null_rates(tp_trunc, context=trunc_member.name)

    exact_src = ws.write_event_source(
        events,
        _make_full_coverage(logins, [repo], "2026-03-04T05:00:00Z", "2026-03-11T04:00:00Z"),
        filename="exact.json",
    )
    rep_exact = ws.run_throughput(
        days=7,
        as_of="2026-03-11T14:30:00-04:00",
        tz="America/New_York",
        cfg=tp_cfg,
        src=exact_src,
    )
    tp_exact = _get_throughput(_find_profile(rep_exact, eng.name))
    assert tp_exact["status"] == "complete"
    assert (tp_exact["functional_prs"], tp_exact["active_days"], tp_exact["qualifying_days"]) == (3, 2, 1)
    assert tp_exact["qualifying_prs"] == 2
    _assert_rate_matches(tp_exact["mean_per_active_day"], 1.5, label="dst_active_mean")
    _assert_rate_matches(tp_exact["mean_per_coding_day"], 2.0, label="dst_coding_mean")
    _assert_rate_matches(tp_exact["median_per_coding_day"], 2.0, label="dst_coding_median")
    assert (tp_exact["scheduled_days"], tp_exact["scheduled_functional_prs"], tp_exact["off_schedule_functional_prs"]) == (5, 3, 0)
    _assert_rate_matches(tp_exact["mean_per_scheduled_workday"], 0.6, label="dst_scheduled_mean")


def test_scheduled_workday_rate_pto_holidays_tenure_off_schedule_and_calendar_gaps(
    tmp_path: Path,
) -> None:
    """INV-5: Tenure ramp/end, PTO, holidays, off-schedule work, and calendar_status gap disclosure."""
    ws = AscendWorkspace(tmp_path)
    m_sched = SyntheticMember(name="Engineer Schedule", github="eng-sched")
    m_end = SyntheticMember(name="Engineer Departed", github="eng-end")
    m_partcal = SyntheticMember(name="Engineer PartialCal", github="eng-partcal")
    m_nocal = SyntheticMember(name="Engineer NoCal", github="eng-nocal")
    ws.seed_members(m_sched, m_end, m_partcal, m_nocal)

    repo = "acme-synth/workflow"
    logins = ["eng-sched", "eng-end", "eng-partcal", "eng-nocal"]
    tp_cfg = ws.write_throughput_config(
        [repo],
        logins,
        {
            "eng-sched": _calendar(
                "2026-04-01",
                "2026-04-30",
                employed_from="2026-04-08",
                pto_dates=["2026-04-15"],
                holiday_dates=["2026-04-10"],
            ),
            "eng-end": _calendar("2026-04-01", "2026-04-30", employed_until="2026-04-09"),
            "eng-partcal": _calendar("2026-04-06", "2026-04-12"),
            # eng-nocal intentionally omitted from calendars
        },
    )

    events = [
        *_expand_daily_pr_plan(
            "sched",
            "eng-sched",
            repo,
            [
                ("2026-04-08", 2),  # Wed scheduled
                ("2026-04-09", 1),  # Thu scheduled
                ("2026-04-10", 1),  # Fri holiday (off-schedule)
                ("2026-04-11", 2),  # Sat weekend (off-schedule)
                ("2026-04-14", 6),  # Tue scheduled
                ("2026-04-15", 3),  # Wed PTO (off-schedule)
            ],
        ),
        *_expand_daily_pr_plan("end", "eng-end", repo, [("2026-04-06", 2), ("2026-04-09", 2)]),
        *_expand_daily_pr_plan("partcal", "eng-partcal", repo, [("2026-04-07", 2), ("2026-04-08", 4)]),
        *_expand_daily_pr_plan("nocal", "eng-nocal", repo, [("2026-04-07", 2), ("2026-04-08", 4)]),
    ]
    ev_src = ws.write_event_source(
        events,
        _make_full_coverage(logins, [repo], "2026-04-06T00:00:00Z", "2026-04-20T00:00:00Z"),
    )
    rep = ws.run_throughput(days=14, as_of="2026-04-20T12:00:00Z", cfg=tp_cfg, src=ev_src)

    tp_sched = _get_throughput(_find_profile(rep, m_sched.name))
    assert tp_sched["status"] == "complete"
    assert not _throughput_discloses_calendar_gap(tp_sched), (
        f"Unexpected calendar gap flag on fully covered engineer: {tp_sched!r}"
    )
    assert (tp_sched["scheduled_days"], tp_sched["scheduled_functional_prs"], tp_sched["off_schedule_functional_prs"]) == (6, 9, 6)
    _assert_rate_matches(tp_sched["mean_per_scheduled_workday"], 1.5, label="scheduled_mean")
    assert (tp_sched["functional_prs"], tp_sched["active_days"], tp_sched["qualifying_days"], tp_sched["qualifying_prs"]) == (15, 6, 4, 13)
    _assert_rate_matches(tp_sched["mean_per_active_day"], 2.5, label="active_mean")
    _assert_rate_matches(tp_sched["mean_per_coding_day"], 3.25, label="coding_mean")
    _assert_rate_matches(tp_sched["median_per_coding_day"], 2.5, label="coding_median")

    tp_end = _get_throughput(_find_profile(rep, m_end.name))
    assert tp_end["status"] == "complete"
    assert (tp_end["scheduled_days"], tp_end["scheduled_functional_prs"], tp_end["off_schedule_functional_prs"]) == (4, 4, 0)
    _assert_rate_matches(tp_end["mean_per_scheduled_workday"], 1.0, label="employed_until_rate")

    # Calendar gap suppresses ONLY scheduled rate; disclosed via calendar_status (or coverage)
    for gap_member in (m_partcal, m_nocal):
        tp_gap = _get_throughput(_find_profile(rep, gap_member.name))
        assert tp_gap["mean_per_scheduled_workday"] is None
        assert (tp_gap["functional_prs"], tp_gap["qualifying_days"], tp_gap["qualifying_prs"]) == (6, 2, 6)
        _assert_rate_matches(tp_gap["mean_per_coding_day"], 3.0, label=f"{gap_member.name}.coding_mean")
        _assert_rate_matches(tp_gap["median_per_coding_day"], 3.0, label=f"{gap_member.name}.coding_median")
        _assert_rate_matches(tp_gap["mean_per_active_day"], 3.0, label=f"{gap_member.name}.active_mean")
        assert _throughput_discloses_calendar_gap(tp_gap), (
            f"Expected calendar gap disclosure (calendar_status or coverage) for {gap_member.name}: {tp_gap!r}"
        )


def test_coverage_states_zero_pr_vs_incomplete_and_standing_suppression(tmp_path: Path) -> None:
    """INV-6: Complete zero-PR observed zero vs partial/failed incomplete suppression."""
    ws = AscendWorkspace(tmp_path)
    m_active = SyntheticMember(name="Engineer FullActive", github="eng-full")
    m_zero = SyntheticMember(name="Engineer ValidZero", github="eng-zero")
    m_partial = SyntheticMember(name="Engineer PartialCov", github="eng-partial")
    m_failed = SyntheticMember(name="Engineer FailedCov", github="eng-failed")
    ws.seed_members(m_active, m_zero, m_partial, m_failed)

    repo = "acme-synth/catalog"
    logins = ["eng-full", "eng-zero", "eng-partial", "eng-failed"]
    tp_cfg = ws.write_throughput_config(
        [repo], logins, {login: _calendar("2026-04-01", "2026-04-30") for login in logins}
    )
    ev_src = ws.write_event_source(
        [
            *_expand_daily_pr_plan("full", "eng-full", repo, [("2026-04-06", 2), ("2026-04-08", 2)]),
            *_expand_daily_pr_plan("part", "eng-partial", repo, [("2026-04-07", 1)]),
        ],
        [
            *_make_full_coverage(["eng-full", "eng-zero"], [repo], "2026-04-06T00:00:00Z", "2026-04-11T00:00:00Z", status="complete"),
            *_make_full_coverage(["eng-partial"], [repo], "2026-04-06T00:00:00Z", "2026-04-11T00:00:00Z", status="partial"),
            *_make_full_coverage(["eng-failed"], [repo], "2026-04-06T00:00:00Z", "2026-04-11T00:00:00Z", status="failed"),
        ],
    )
    rep = ws.run_throughput(days=5, as_of="2026-04-11T12:00:00Z", cfg=tp_cfg, src=ev_src)

    tp_zero = _get_throughput(_find_profile(rep, m_zero.name))
    assert tp_zero["status"] == "complete"
    assert (tp_zero["functional_prs"], tp_zero["qualifying_days"], tp_zero["active_days"]) == (0, 0, 0)
    assert (tp_zero["scheduled_days"], tp_zero["scheduled_functional_prs"], tp_zero["off_schedule_functional_prs"]) == (5, 0, 0)
    assert tp_zero["mean_per_coding_day"] is None
    assert tp_zero["median_per_coding_day"] is None
    assert tp_zero["mean_per_active_day"] is None
    _assert_rate_matches(tp_zero["mean_per_scheduled_workday"], 0.0, label="valid_zero_scheduled")

    for inc_member in (m_partial, m_failed):
        prof_inc = _find_profile(rep, inc_member.name)
        tp_inc = _get_throughput(prof_inc)
        assert tp_inc["status"] == "incomplete"
        _assert_null_rates(tp_inc, context=inc_member.name)
        assert _coverage_discloses_gap(tp_inc["coverage"])
        standing = prof_inc.get("standing")
        if isinstance(standing, dict):
            for st_key, st_val in standing.items():
                if "throughput" in st_key.lower() or "coding_day" in st_key.lower():
                    assert st_val is None


def test_stateless_stale_window_and_overlapping_receipt_stitching(tmp_path: Path) -> None:
    """INV-7: Stateless stale evidence rejection and single-file overlapping receipt stitching."""
    ws = AscendWorkspace(tmp_path)
    eng = SyntheticMember(name="Engineer Sequence", github="eng-seq")
    ws.seed_members(eng)

    repo = "acme-synth/pipeline"
    tp_cfg = ws.write_throughput_config(
        [repo], ["eng-seq"], {"eng-seq": _calendar("2026-03-01", "2026-03-31")}
    )

    prior_events = [
        _pr_event("pr-mar5-a", author="eng-seq", repository=repo, created_at="2026-03-05T10:00:00Z"),
        _pr_event("pr-mar5-b", author="eng-seq", repository=repo, created_at="2026-03-05T14:00:00Z"),
        _pr_event("pr-mar6-shared", author="eng-seq", repository=repo, created_at="2026-03-06T11:00:00Z"),
    ]
    prior_cov = _make_full_coverage(["eng-seq"], [repo], "2026-03-02T00:00:00Z", "2026-03-07T00:00:00Z")
    prior_src = ws.write_event_source(prior_events, prior_cov, filename="prior_batch.json")

    # Step 1: Fresh over [Mar 2, Mar 7) -> complete
    rep1 = ws.run_throughput(days=5, as_of="2026-03-07T12:00:00Z", cfg=tp_cfg, src=prior_src)
    tp1 = _get_throughput(_find_profile(rep1, eng.name))
    assert (tp1["status"], tp1["functional_prs"], tp1["qualifying_days"]) == ("complete", 3, 1)

    # Step 2: Newer --as-of [Mar 5, Mar 10) supplied with stale [Mar 2, Mar 7) evidence alone -> incomplete
    rep2_stale = ws.run_throughput(days=5, as_of="2026-03-10T12:00:00Z", cfg=tp_cfg, src=prior_src)
    tp2_stale = _get_throughput(_find_profile(rep2_stale, eng.name))
    assert tp2_stale["status"] == "incomplete"
    _assert_null_rates(tp2_stale, context="stale receipt at newer --as-of")

    # Step 3: Stateless single input file supplying BOTH prior [Mar 2, Mar 7) and current
    # overlapping [Mar 6, Mar 10) complete receipts plus duplicated `pr-mar6-shared` record.
    current_events = [
        _pr_event("pr-mar6-shared", author="eng-seq", repository=repo, created_at="2026-03-06T11:00:00Z"),
        _pr_event("pr-mar9-a", author="eng-seq", repository=repo, created_at="2026-03-09T10:00:00Z"),
        _pr_event("pr-mar9-b", author="eng-seq", repository=repo, created_at="2026-03-09T16:00:00Z"),
    ]
    current_cov = _make_full_coverage(["eng-seq"], [repo], "2026-03-06T00:00:00Z", "2026-03-10T00:00:00Z")
    stitched_src = ws.write_event_source(
        [*prior_events, *current_events],
        [*prior_cov, *current_cov],
        filename="stitched_batch.json",
    )

    rep3 = ws.run_throughput(days=5, as_of="2026-03-10T12:00:00Z", cfg=tp_cfg, src=stitched_src)
    tp3 = _get_throughput(_find_profile(rep3, eng.name))
    assert tp3["status"] == "complete"
    assert (tp3["functional_prs"], tp3["active_days"], tp3["qualifying_days"], tp3["qualifying_prs"]) == (5, 3, 2, 4)
    _assert_rate_matches(tp3["mean_per_coding_day"], 2.0, label="stitched_coding_mean")
    _assert_rate_matches(tp3["median_per_coding_day"], 2.0, label="stitched_coding_median")


def test_identity_aliases_and_allowed_repository_scoping(tmp_path: Path) -> None:
    """INV-8: Explicit identity aliases across allowed repos; private repos and strangers excluded."""
    ws = AscendWorkspace(tmp_path)
    m_alias = SyntheticMember(name="Engineer Aliased", github="eng-aliased")
    m_peer = SyntheticMember(name="Engineer Peer", github="eng-peer")
    ws.seed_members(m_alias, m_peer)

    repo_a, repo_b = "acme-synth/api", "acme-synth/worker"
    private_repo = "personal-sandbox/private-notes"
    tp_cfg = ws.write_throughput_config(
        [repo_a, repo_b],
        {"eng-aliased": ["eng-aliased", "eng-aliased-alt"], "eng-peer": ["eng-peer"]},
        {"eng-aliased": _calendar("2026-04-01", "2026-04-30"), "eng-peer": _calendar("2026-04-01", "2026-04-30")},
    )

    events = [
        _pr_event("al-1", author="eng-aliased", repository=repo_a, created_at="2026-04-07T10:00:00Z"),
        _pr_event("al-2", author="eng-aliased-alt", repository=repo_b, created_at="2026-04-07T15:00:00Z"),
        _pr_event("priv-1", author="eng-aliased", repository=private_repo, created_at="2026-04-08T11:00:00Z"),
        _pr_event("priv-2", author="eng-aliased-alt", repository=private_repo, created_at="2026-04-08T12:00:00Z"),
        _pr_event("stranger-1", author="external-contributor", repository=repo_a, created_at="2026-04-07T16:00:00Z"),
    ]

    # Alias coverage failure on repo_b marks Engineer Aliased incomplete without polluting peer
    gap_src = ws.write_event_source(
        events,
        [
            *_make_full_coverage(["eng-aliased", "eng-peer"], [repo_a, repo_b], "2026-04-06T00:00:00Z", "2026-04-11T00:00:00Z"),
            *_make_full_coverage(["eng-aliased-alt"], [repo_a], "2026-04-06T00:00:00Z", "2026-04-11T00:00:00Z"),
            *_make_full_coverage(["eng-aliased-alt"], [repo_b], "2026-04-06T00:00:00Z", "2026-04-11T00:00:00Z", status="failed"),
        ],
        filename="alias_gap.json",
    )
    rep_gap = ws.run_throughput(days=5, as_of="2026-04-11T12:00:00Z", cfg=tp_cfg, src=gap_src)
    tp_alias_gap = _get_throughput(_find_profile(rep_gap, m_alias.name))
    assert tp_alias_gap["status"] == "incomplete"
    _assert_null_rates(tp_alias_gap, context="alias failed coverage")

    tp_peer = _get_throughput(_find_profile(rep_gap, m_peer.name))
    assert (tp_peer["status"], tp_peer["functional_prs"]) == ("complete", 0)

    # Full coverage across allowed repos joins primary + alias while ignoring private_repo
    full_src = ws.write_event_source(
        events,
        _make_full_coverage(["eng-aliased", "eng-aliased-alt", "eng-peer"], [repo_a, repo_b], "2026-04-06T00:00:00Z", "2026-04-11T00:00:00Z"),
        filename="alias_full.json",
    )
    rep_full = ws.run_throughput(days=5, as_of="2026-04-11T12:00:00Z", cfg=tp_cfg, src=full_src)
    tp_full = _get_throughput(_find_profile(rep_full, m_alias.name))
    assert tp_full["status"] == "complete"
    assert (tp_full["functional_prs"], tp_full["qualifying_days"], tp_full["qualifying_prs"]) == (2, 1, 2)
    assert (tp_full["scheduled_days"], tp_full["scheduled_functional_prs"], tp_full["off_schedule_functional_prs"]) == (5, 2, 0)
    _assert_rate_matches(tp_full["mean_per_scheduled_workday"], 0.4, label="alias_scheduled_rate")


def _generate_member_property_schedule(
    rng: random.Random,
    idx: int,
    member: SyntheticMember,
    repos: list[str],
    window_start: date,
    days: int,
) -> tuple[list[str], dict[str, Any], list[dict[str, Any]]]:
    alias = f"{member.github}-alt"
    weekdays = [
        (window_start + timedelta(days=off)).isoformat()
        for off in range(days)
        if (window_start + timedelta(days=off)).weekday() < 5
    ]
    if idx == 4:
        pto_list, holiday_list = weekdays, []
    else:
        chosen = rng.sample(weekdays, k=2)
        pto_list, holiday_list = [chosen[0]], [chosen[1]]

    calendar = _calendar("2026-05-01", "2026-05-31", pto_dates=pto_list, holiday_dates=holiday_list)
    member_events: list[dict[str, Any]] = []
    for offset in range(days):
        cur_day = window_start + timedelta(days=offset)
        for p_idx in range(rng.choice([0, 0, 1, 2, 3, 4])):
            ts = datetime.combine(cur_day, time(hour=9 + (p_idx * 2), minute=15), tzinfo=UTC).isoformat()
            member_events.append(
                _pr_event(
                    f"{member.github}-d{offset}-p{p_idx}",
                    author=rng.choice([member.github, alias]),
                    repository=rng.choice(repos),
                    created_at=ts,
                    changed_files=[f"src/module_{idx}/handler_{p_idx}.py"],
                )
            )
    return [member.github, alias], calendar, member_events


def _assert_member_matches_reference_and_laws(
    member: SyntheticMember,
    expected_t2: dict[str, Any],
    tp2: dict[str, Any],
    tp3: dict[str, Any],
    tp_perm: dict[str, Any],
) -> None:
    assert (tp2["status"], tp3["status"], tp_perm["status"]) == ("complete", "complete", "complete")
    int_keys = (
        "qualifying_days",
        "qualifying_prs",
        "active_days",
        "functional_prs",
        "scheduled_days",
        "scheduled_functional_prs",
        "off_schedule_functional_prs",
    )
    for int_key in int_keys:
        assert tp2[int_key] == expected_t2[int_key], f"{member.name}.{int_key} mismatch"
        assert tp_perm[int_key] == tp2[int_key], f"{member.name}.{int_key} permutation mismatch"

    for rate_key in RATE_KEYS:
        _assert_rate_matches(tp2[rate_key], expected_t2[rate_key], label=f"{member.name}.{rate_key}", tol=0.01)
        assert tp_perm[rate_key] == tp2[rate_key], f"{member.name}.{rate_key} permutation mismatch"

    assert tp2["scheduled_functional_prs"] + tp2["off_schedule_functional_prs"] == tp2["functional_prs"]
    assert tp2["qualifying_prs"] <= tp2["functional_prs"]
    assert tp3["qualifying_days"] <= tp2["qualifying_days"]
    assert tp3["qualifying_prs"] <= tp2["qualifying_prs"]
    assert tp3["functional_prs"] == tp2["functional_prs"]
    assert tp3["active_days"] == tp2["active_days"]
    assert tp3["mean_per_active_day"] == tp2["mean_per_active_day"]
    assert tp3["mean_per_scheduled_workday"] == tp2["mean_per_scheduled_workday"]


def test_reference_model_and_metamorphic_relations_across_schedules(tmp_path: Path) -> None:
    """INV-9: Reference model agreement, conservation, threshold monotonicity, and idempotence."""
    rng = random.Random(20261212)
    ws = AscendWorkspace(tmp_path)
    repos = ["acme-synth/service-a", "acme-synth/service-b"]
    window_start, days, as_of_iso = date(2026, 5, 4), 10, "2026-05-14T15:00:00Z"

    members = [SyntheticMember(name=f"Engineer Prop {idx}", github=f"eng-prop-{idx}") for idx in range(5)]
    ws.seed_members(*members)

    identities: dict[str, list[str]] = {}
    calendars: dict[str, dict[str, Any]] = {}
    events: list[dict[str, Any]] = []
    for idx, member in enumerate(members):
        aliases, cal, member_evs = _generate_member_property_schedule(rng, idx, member, repos, window_start, days)
        identities[member.github] = aliases
        calendars[member.github] = cal
        events.extend(member_evs)

    all_logins = [alias for group in identities.values() for alias in group]
    coverage = _make_full_coverage(all_logins, repos, "2026-05-04T00:00:00Z", "2026-05-14T00:00:00Z")
    tp_cfg = ws.write_throughput_config(repos, identities, calendars)
    src_ordered = ws.write_event_source(events, coverage, filename="ordered.json")

    permuted_events = list(events) + rng.sample(events, k=min(10, len(events)))
    rng.shuffle(permuted_events)
    permuted_cov = list(coverage) + list(coverage[:4])
    rng.shuffle(permuted_cov)
    src_permuted = ws.write_event_source(permuted_events, permuted_cov, filename="permuted.json")

    rep_t2 = ws.run_throughput(days=days, as_of=as_of_iso, cfg=tp_cfg, src=src_ordered, threshold=2)
    rep_t3 = ws.run_throughput(days=days, as_of=as_of_iso, cfg=tp_cfg, src=src_ordered, threshold=3)
    rep_perm = ws.run_throughput(days=days, as_of=as_of_iso, cfg=tp_cfg, src=src_permuted, threshold=2)

    for member in members:
        cal = calendars[member.github]
        expected_t2 = _reference_throughput(
            events=events,
            allowed_repos=set(repos),
            aliases=set(identities[member.github]),
            as_of_iso=as_of_iso,
            days=days,
            tz_name="UTC",
            threshold=2,
            employed_from=date.fromisoformat(cal["employed_from"]),
            employed_until=None,
            pto_dates={date.fromisoformat(d) for d in cal["pto_dates"]},
            holiday_dates={date.fromisoformat(d) for d in cal["holiday_dates"]},
        )
        _assert_member_matches_reference_and_laws(
            member,
            expected_t2,
            _get_throughput(_find_profile(rep_t2, member.name)),
            _get_throughput(_find_profile(rep_t3, member.name)),
            _get_throughput(_find_profile(rep_perm, member.name)),
        )

    tp_all_pto = _get_throughput(_find_profile(rep_t2, members[4].name))
    assert (tp_all_pto["scheduled_days"], tp_all_pto["scheduled_functional_prs"]) == (0, 0)
    assert tp_all_pto["mean_per_scheduled_workday"] is None

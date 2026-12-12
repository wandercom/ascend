"""Independent acceptance tests for Ascend engineering-day PR throughput and freshness.

Authority: Normative (TESTING.md T3, H1-H4).
Oracle provenance: Direct and Derived solely from task.txt, ANALYSIS_STANDARD.md,
and the Validator's source-free public contract (messages cdb8b50a0b02e2c1 and
04561a12bc303bf4). No implementation or Coder-authored tests were read (T1, T41).

Strategy (TESTING.md T5):
```yaml
- id: INV-1
  invariant: >-
    Default report-analysis without throughput config/refresh preserves existing
    report structure/metrics, marks throughput unavailable with null rates, makes
    no live network/gh calls, and never mutates an ambient/live home database.
  cites: task.txt#L2-L3; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4
  oracle: direct
  kind: behavior
  fidelity: real CLI subprocess against isolated synthetic HOME + outer canary DB
  falsifier: >-
    CLI mutates live/isolated DB on read-only render, drops existing profile keys,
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
  cites: task.txt#L4; ANALYSIS_STANDARD.md#Gate-1; validator@cdb8b50a0b02e2c1
  oracle: direct
  kind: behavior
  fidelity: real CLI subprocess + synthetic --event-source JSON
  falsifier: >-
    Unknown/null changed_files silently counted as functional or dropped from
    classification_counts, mixed source+test PR rejected, or lockfile/docs PR counted.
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
    coding-day stats; calendar gaps suppress only mean_per_scheduled_workday with disclosure.
  cites: task.txt#L5; ANALYSIS_STANDARD.md#0.4,1.5-Gate-6; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4
  oracle: derived
  kind: behavior
  fidelity: real CLI subprocess across multi-engineer cohort with ramp, end-date, PTO, and gaps
  falsifier: >-
    Inactive weekday reduces scheduled_days, leave/weekend PR inflates scheduled rate,
    employed_until is exclusive, or calendar gap suppresses coding-day rates / invents PTO rate.
  class: Critical

- id: INV-6
  invariant: >-
    Complete zero-PR coverage yields observed zero scheduled rate and null zero-denominator
    coding/active rates, whereas partial/failed/missing coverage yields incomplete status,
    null rates (never 0.0), and suppresses comparative throughput standing.
  cites: task.txt#L3,L6; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4
  oracle: direct
  kind: forcing
  fidelity: real CLI subprocess with complete-empty, partial, failed, and full peers
  falsifier: >-
    Incomplete coverage emits 0.0 scheduled rate or status=="complete", or ranks an
    incomplete-coverage engineer as bottom standing against complete peers.
  class: Critical

- id: INV-7
  invariant: >-
    Advancing --as-of into an uncovered interval cannot claim freshness; supplying an
    overlapping complete receipt stitches persisted and new coverage to complete and
    counts overlapping PR events idempotently once.
  cites: task.txt#L3; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4
  oracle: law
  kind: sequence
  fidelity: real CLI subprocess across multi-step persisted state in isolated HOME
  falsifier: >-
    Stale DB renders status=="complete" at newer --as-of, or overlapping refresh
    double-counts PRs across adjacent/overlapping windows.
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

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import statistics
import subprocess
import sys
from typing import Any
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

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
            if match:
                token = match.group(1)
                if not token.startswith("-"):
                    positionals.append(token)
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
    assert roster_help.returncode == 0, (
        f"Expected public `roster-add --help` to succeed, got {roster_help.returncode}: "
        f"{roster_help.stderr}"
    )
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

        # Tripwire `gh` executable proves `--event-source` and non-refresh runs
        # never shell out to live GitHub CLI or touch external repositories.
        gh_script = self.tripwire_bin / "gh"
        gh_script.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{self.gh_tripwire_log}"\n'
            'echo "Blocked live gh invocation in synthetic test" >&2\n'
            "exit 97\n",
            encoding="utf-8",
        )
        gh_script.chmod(0o755)

        # Canary file simulating an external live home DB outside isolated HOME.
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

    def add_member(self, member: SyntheticMember) -> None:
        """Register a synthetic engineer via public `ascend roster-add`."""
        env = self.build_env()
        spec = _discover_cli_spec(env)
        argv = self._build_roster_add_args(spec, member)
        proc = self.run_cli(["roster-add", *argv], check=False)
        if proc.returncode != 0 and spec.needs_init:
            init_help = self.run_cli(["init", "--help"], check=False)
            if init_help.returncode == 0:
                self.run_cli(["init"], check=False)
                proc = self.run_cli(["roster-add", *argv], check=False)
        if proc.returncode != 0:
            pytest.fail(
                f"`ascend roster-add` failed for {member.name} ({ proc.returncode }):\n"
                f"ARGS: {argv}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )

    @staticmethod
    def _match_positional_member_field(pos_token: str, member: SyntheticMember) -> tuple[str, str] | None:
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

    def snapshot_ascend_home_digests(self) -> dict[str, str]:
        """Compute sha256 digests of all files under isolated `~/.ascend`."""
        ascend_dir = self.home_dir / ".ascend"
        if not ascend_dir.exists():
            return {}
        digests: dict[str, str] = {}
        for path in sorted(ascend_dir.rglob("*")):
            if path.is_file():
                rel = str(path.relative_to(ascend_dir))
                digests[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return digests


def _member_name_of(profile: dict[str, Any]) -> str:
    """Extract member name from a report profile without over-constraining member shape."""
    raw = profile.get("member")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for key in ("name", "full_name", "display_name", "member"):
            if isinstance(raw.get(key), str):
                return raw[key]
    pytest.fail(f"Could not extract member name from profile['member']: {raw!r}")


def _find_profile(report: dict[str, Any], member_name: str) -> dict[str, Any]:
    """Locate a synthetic engineer profile in `report['engineers']` by member name."""
    assert "period" in report, f"Missing top-level 'period' key in {list(report)}"
    assert "note" in report, f"Missing top-level 'note' key in {list(report)}"
    engineers = report.get("engineers")
    assert isinstance(engineers, list), f"Expected top-level 'engineers' list, got {type(engineers)}"
    matches = [prof for prof in engineers if _member_name_of(prof) == member_name]
    assert len(matches) == 1, (
        f"Expected exactly 1 profile for {member_name!r}, found {len(matches)} "
        f"among {[_member_name_of(p) for p in engineers]}"
    )
    profile = matches[0]
    missing_profile_keys = REQUIRED_PROFILE_KEYS - set(profile.keys())
    assert not missing_profile_keys, (
        f"Profile for {member_name!r} missing required existing keys: {sorted(missing_profile_keys)}"
    )
    return profile


def _get_throughput(profile: dict[str, Any]) -> dict[str, Any]:
    """Validate and return `profile['throughput']` with all contracted keys present."""
    assert "throughput" in profile, f"Missing 'throughput' on profile: {list(profile.keys())}"
    tp = profile["throughput"]
    assert isinstance(tp, dict), f"Expected dict for profile['throughput'], got {type(tp)}"
    missing = REQUIRED_THROUGHPUT_KEYS - set(tp.keys())
    assert not missing, f"profile['throughput'] missing contracted keys: {sorted(missing)}"
    assert tp["status"] in {"complete", "incomplete", "unavailable"}, (
        f"Unexpected throughput.status: {tp['status']!r}"
    )
    return tp


def _classification_bucket(counts: dict[str, Any], needle: str) -> int:
    """Sum integer counts in `classification_counts` whose key matches `needle`."""
    assert isinstance(counts, dict), f"Expected classification_counts dict, got {counts!r}"
    total = 0
    for key, val in counts.items():
        assert isinstance(val, int) and not isinstance(val, bool) and val >= 0, (
            f"Invalid classification count {key!r}: {val!r}"
        )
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
    """Return True iff `profile.throughput.coverage` visibly discloses an incomplete/missing gap."""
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


def _assert_no_verdict_or_mental_state_labels(payload: Any) -> None:
    """Verify report JSON introduces no mental-state inferences or single verdict scores."""
    serialized = json.dumps(payload, sort_keys=True).lower()
    for forbidden in FORBIDDEN_VERDICT_SUBSTRINGS:
        assert forbidden not in serialized, (
            f"Forbidden score/mental-state token {forbidden!r} found in report output"
        )


def _make_full_coverage(
    logins: list[str],
    repositories: list[str],
    from_utc: str,
    until_utc: str,
    *,
    status: str = "complete",
) -> list[dict[str, str]]:
    """Create coverage receipts across every `(login, repository)` pair."""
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
    """Construct a synthetic `--event-source` PR record using only contracted fields."""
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
        if ev["id"] in seen_ids:
            continue
        if not _is_reference_functional_event(ev, allowed_repos, aliases):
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


def _assert_rate_matches(observed: Any, expected: float | None, *, label: str, tol: float = 1e-9) -> None:
    if expected is None:
        assert observed is None, f"Expected {label} to be None (null), got {observed!r}"
    else:
        assert isinstance(observed, (int, float)) and not isinstance(observed, bool), (
            f"Expected numeric rate for {label}, got {observed!r}"
        )
        assert float(observed) == pytest.approx(expected, abs=tol), (
            f"Mismatch for {label}: observed={observed!r}, expected={expected!r}"
        )


# ---------------------------------------------------------------------------
# Acceptance Tests
# ---------------------------------------------------------------------------


def test_default_invocation_preserves_report_and_protects_databases(tmp_path: Path) -> None:
    """INV-1 (Authority: Normative).

    Cites: task.txt#L2-L3; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4.
    Falsifier:
      - `report-analysis --json` without `--throughput-config`/`--refresh` omits preserved
        report fields, sets throughput.status != "unavailable", or emits 0.0 instead of null.
      - Providing `--throughput-config` WITHOUT `--refresh` over an uncovered interval
        falsely claims complete freshness.
      - Read-only non-refresh rendering mutates isolated `~/.ascend` files or outer live DB.
      - Refreshing throughput alters existing `metrics`, `frameworks`, `level`, `cohort`,
        or engineer order, or emits mental-state / verdict-score fields.
    """
    ws = AscendWorkspace(tmp_path)
    alpha = SyntheticMember(name="Engineer Alpha", github="eng-alpha", level="Senior")
    beta = SyntheticMember(name="Engineer Beta", github="eng-beta", level="Staff")
    ws.add_member(alpha)
    ws.add_member(beta)

    baseline = ws.run_report_json()
    _assert_no_verdict_or_mental_state_labels(baseline)

    baseline_order = [_member_name_of(p) for p in baseline["engineers"]]
    for member in (alpha, beta):
        prof = _find_profile(baseline, member.name)
        tp = _get_throughput(prof)
        assert tp["status"] == "unavailable"
        for rate_key in RATE_KEYS:
            assert tp[rate_key] is None, f"{rate_key} must be null when unavailable"

    # Configured without `--refresh` over an uncovered window must NOT claim complete data.
    repo = "acme-synth/core-service"
    tp_cfg = ws.write_json(
        "throughput_config.json",
        {
            "repositories": [repo],
            "identities": {
                "eng-alpha": ["eng-alpha"],
                "eng-beta": ["eng-beta"],
            },
            "calendars": {
                "eng-alpha": {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-04-01",
                    "covered_until": "2026-04-30",
                    "pto_dates": [],
                    "holiday_dates": [],
                },
                "eng-beta": {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-04-01",
                    "covered_until": "2026-04-30",
                    "pto_dates": [],
                    "holiday_dates": [],
                },
            },
        },
    )
    unrefreshed = ws.run_report_json(
        [
            "--days",
            "5",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-04-11T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
        ]
    )
    for member in (alpha, beta):
        tp_no_refresh = _get_throughput(_find_profile(unrefreshed, member.name))
        assert tp_no_refresh["status"] in {"unavailable", "incomplete"}
        for rate_key in RATE_KEYS:
            assert tp_no_refresh[rate_key] is None

    # Opt-in `--refresh` populates throughput while preserving all existing report fields & order.
    ev_src = ws.write_json(
        "events.json",
        {
            "events": [
                _pr_event(
                    "pr-a1",
                    author="eng-alpha",
                    repository=repo,
                    created_at="2026-04-07T10:00:00Z",
                ),
                _pr_event(
                    "pr-a2",
                    author="eng-alpha",
                    repository=repo,
                    created_at="2026-04-07T15:00:00Z",
                ),
            ],
            "coverage": _make_full_coverage(
                ["eng-alpha", "eng-beta"],
                [repo],
                "2026-04-06T00:00:00Z",
                "2026-04-11T00:00:00Z",
            ),
        },
    )
    refreshed = ws.run_report_json(
        [
            "--refresh",
            "--days",
            "5",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-04-11T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(ev_src),
        ]
    )
    _assert_no_verdict_or_mental_state_labels(refreshed)
    assert [_member_name_of(p) for p in refreshed["engineers"]] == baseline_order

    for member in (alpha, beta):
        base_prof = _find_profile(baseline, member.name)
        ref_prof = _find_profile(refreshed, member.name)
        for preserved_key in ("level", "cohort", "metrics", "frameworks"):
            assert ref_prof[preserved_key] == base_prof[preserved_key], (
                f"Existing field {preserved_key!r} changed after throughput refresh"
            )

    alpha_tp = _get_throughput(_find_profile(refreshed, alpha.name))
    assert alpha_tp["status"] == "complete"
    assert alpha_tp["functional_prs"] == 2
    assert alpha_tp["qualifying_days"] == 1

    # Once initialized, read-only `report-analysis --json` without `--refresh` must not mutate DB.
    pre_readonly_digests = ws.snapshot_ascend_home_digests()
    _ = ws.run_report_json()
    post_readonly_digests = ws.snapshot_ascend_home_digests()
    assert post_readonly_digests == pre_readonly_digests, (
        "Read-only `report-analysis --json` mutated initialized `~/.ascend` files"
    )


def test_coding_day_and_active_day_math_thresholds_and_immutable_id_dedup(tmp_path: Path) -> None:
    """INV-2 (Authority: Normative).

    Cites: task.txt#L4; validator@cdb8b50a0b02e2c1.
    Derivation over 7 completed UTC days [2026-04-06 .. 2026-04-12] (as-of 2026-04-13T12:00:00Z):
      - Mon 2026-04-06: 2 PRs (`id-m1`, `id-m2`) with IDENTICAL titles -> both count (2).
      - Tue 2026-04-07: 3 PRs (`id-t1`, `id-t2`, `id-t3`), plus duplicate `id-t1` with
        edited title -> deduplicates by immutable ID to 3 PRs.
      - Wed 2026-04-08: 7 PRs (`id-w1` .. `id-w7`) -> 7 PRs.
      - Thu 2026-04-09: 1 PR (`id-th1`) -> 1 PR (single-PR day).
      - Fri 2026-04-10: 1 PR (`id-f1`) -> 1 PR (single-PR day).
      - Sat/Sun: 0 PRs.
      Total functional_prs = 2 + 3 + 7 + 1 + 1 = 14; active_days = 5; mean_per_active_day = 2.8.
      Default threshold (2): qualifying days have [2, 3, 7] -> qualifying_days = 3,
      qualifying_prs = 12, mean_per_coding_day = 4.0, median_per_coding_day = 3.0.
      Threshold 3: qualifying days have [3, 7] -> qualifying_days = 2, qualifying_prs = 10,
      mean_per_coding_day = 5.0, median_per_coding_day = 5.0.
      Threshold 1: qualifying_days = 5, qualifying_prs = 14, mean = 2.8, median = 2.0.
      Threshold 10: qualifying_days = 0, qualifying_prs = 0, coding mean & median = None,
      while active_days = 5 and mean_per_active_day = 2.8 remain intact.
    Falsifier:
      - Unfiltered numerator bug (`functional_prs / qualifying_days = 14/3 = 4.67 != 4.0`).
      - Dropping single-PR days from `functional_prs` (`12 != 14`).
      - Title-based dedup collapsing `id-m1` and `id-m2` (`1 != 2`) or failing to dedup
        renamed `id-t1` (`4 != 3`).
      - Mean/median swap (`4.0 != 3.0`).
    """
    ws = AscendWorkspace(tmp_path)
    eng = SyntheticMember(name="Engineer Metrics", github="eng-metrics")
    ws.add_member(eng)

    repo = "acme-synth/ledger"
    tp_cfg = ws.write_json(
        "tp_cfg.json",
        {
            "repositories": [repo],
            "identities": {"eng-metrics": ["eng-metrics"]},
            "calendars": {
                "eng-metrics": {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-04-01",
                    "covered_until": "2026-04-30",
                    "pto_dates": [],
                    "holiday_dates": [],
                }
            },
        },
    )

    events: list[dict[str, Any]] = [
        # Two distinct immutable IDs with identical title on 2026-04-06
        _pr_event(
            "id-m1",
            author="eng-metrics",
            repository=repo,
            created_at="2026-04-06T09:00:00Z",
            title="Fix boundary validation",
        ),
        _pr_event(
            "id-m2",
            author="eng-metrics",
            repository=repo,
            created_at="2026-04-06T11:00:00Z",
            title="Fix boundary validation",
        ),
        # Three distinct IDs on 2026-04-07 plus one duplicate ID with updated title
        _pr_event(
            "id-t1",
            author="eng-metrics",
            repository=repo,
            created_at="2026-04-07T09:00:00Z",
            title="WIP: add ledger journal",
        ),
        _pr_event(
            "id-t1",
            author="eng-metrics",
            repository=repo,
            created_at="2026-04-07T09:00:00Z",
            title="Add ledger journal",
        ),
        _pr_event(
            "id-t2",
            author="eng-metrics",
            repository=repo,
            created_at="2026-04-07T13:00:00Z",
            title="Add balance check",
        ),
        _pr_event(
            "id-t3",
            author="eng-metrics",
            repository=repo,
            created_at="2026-04-07T16:00:00Z",
            title="Wire settlement handler",
        ),
        # Single-PR days on Thu and Fri
        _pr_event(
            "id-th1",
            author="eng-metrics",
            repository=repo,
            created_at="2026-04-09T14:00:00Z",
            title="Handle zero-cent adjustment",
        ),
        _pr_event(
            "id-f1",
            author="eng-metrics",
            repository=repo,
            created_at="2026-04-10T14:00:00Z",
            title="Normalize currency code",
        ),
    ]
    # Seven PRs on Wed 2026-04-08
    for idx in range(1, 8):
        events.append(
            _pr_event(
                f"id-w{idx}",
                author="eng-metrics",
                repository=repo,
                created_at=f"2026-04-08T{9 + idx:02d}:00:00Z",
                title=f"Implement ledger step {idx}",
            )
        )

    ev_src = ws.write_json(
        "events.json",
        {
            "events": events,
            "coverage": _make_full_coverage(
                ["eng-metrics"],
                [repo],
                "2026-04-06T00:00:00Z",
                "2026-04-13T00:00:00Z",
            ),
        },
    )

    base_args = [
        "--refresh",
        "--days",
        "7",
        "--timezone",
        "UTC",
        "--as-of",
        "2026-04-13T12:00:00Z",
        "--throughput-config",
        str(tp_cfg),
        "--event-source",
        str(ev_src),
    ]

    # Default threshold (omitted -> 2)
    default_rep = ws.run_report_json(base_args)
    tp_def = _get_throughput(_find_profile(default_rep, eng.name))
    assert tp_def["status"] == "complete"
    assert tp_def["functional_prs"] == 14
    assert tp_def["active_days"] == 5
    _assert_rate_matches(tp_def["mean_per_active_day"], 2.8, label="mean_per_active_day")
    assert tp_def["qualifying_days"] == 3
    assert tp_def["qualifying_prs"] == 12
    _assert_rate_matches(tp_def["mean_per_coding_day"], 4.0, label="mean_per_coding_day")
    _assert_rate_matches(tp_def["median_per_coding_day"], 3.0, label="median_per_coding_day")
    assert tp_def["scheduled_days"] == 5
    assert tp_def["scheduled_functional_prs"] == 14
    assert tp_def["off_schedule_functional_prs"] == 0
    _assert_rate_matches(tp_def["mean_per_scheduled_workday"], 2.8, label="mean_per_scheduled_workday")

    # Threshold = 3
    rep_t3 = ws.run_report_json([*base_args, "--threshold", "3"])
    tp_t3 = _get_throughput(_find_profile(rep_t3, eng.name))
    assert tp_t3["functional_prs"] == 14
    assert tp_t3["active_days"] == 5
    assert tp_t3["qualifying_days"] == 2
    assert tp_t3["qualifying_prs"] == 10
    _assert_rate_matches(tp_t3["mean_per_coding_day"], 5.0, label="mean_per_coding_day@t3")
    _assert_rate_matches(tp_t3["median_per_coding_day"], 5.0, label="median_per_coding_day@t3")

    # Threshold = 1
    rep_t1 = ws.run_report_json([*base_args, "--threshold", "1"])
    tp_t1 = _get_throughput(_find_profile(rep_t1, eng.name))
    assert tp_t1["qualifying_days"] == 5
    assert tp_t1["qualifying_prs"] == 14
    _assert_rate_matches(tp_t1["mean_per_coding_day"], 2.8, label="mean_per_coding_day@t1")
    _assert_rate_matches(tp_t1["median_per_coding_day"], 2.0, label="median_per_coding_day@t1")

    # Threshold = 10 -> zero qualifying days => null coding rates, active rate preserved
    rep_t10 = ws.run_report_json([*base_args, "--threshold", "10"])
    tp_t10 = _get_throughput(_find_profile(rep_t10, eng.name))
    assert tp_t10["status"] == "complete"
    assert tp_t10["qualifying_days"] == 0
    assert tp_t10["qualifying_prs"] == 0
    assert tp_t10["mean_per_coding_day"] is None
    assert tp_t10["median_per_coding_day"] is None
    assert tp_t10["active_days"] == 5
    _assert_rate_matches(tp_t10["mean_per_active_day"], 2.8, label="mean_per_active_day@t10")


def test_pr_classification_exclusions_mixed_changes_and_visible_ambiguous_cases(
    tmp_path: Path,
) -> None:
    """INV-3 (Authority: Normative).

    Cites: task.txt#L4; ANALYSIS_STANDARD.md#Gate-1; validator@cdb8b50a0b02e2c1.
    Falsifier:
      - Missing/null changed_files treated as empty or silently promoted to functional
        or omitted from `classification_counts`.
      - Mixed runtime source + test PR excluded as test-only.
      - Docs-only, test-only, release-only, dependency-only, or mechanical-rollout PRs
        counted in `functional_prs`.
    """
    ws = AscendWorkspace(tmp_path)
    eng_clean = SyntheticMember(name="Engineer Classified", github="eng-class")
    eng_ambig = SyntheticMember(name="Engineer Ambiguous", github="eng-ambig")
    eng_rollout = SyntheticMember(name="Engineer Rollout", github="eng-rollout")
    for member in (eng_clean, eng_ambig, eng_rollout):
        ws.add_member(member)

    repo = "acme-synth/payments"
    logins = ["eng-class", "eng-ambig", "eng-rollout"]
    tp_cfg = ws.write_json(
        "tp_cfg.json",
        {
            "repositories": [repo],
            "identities": {login: [login] for login in logins},
            "calendars": {
                login: {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-04-01",
                    "covered_until": "2026-04-30",
                    "pto_dates": [],
                    "holiday_dates": [],
                }
                for login in logins
            },
        },
    )

    events: list[dict[str, Any]] = [
        # --- eng-class: 3 functional + 4 clearly excluded = 7 total ---
        _pr_event(
            "cls-func-src",
            author="eng-class",
            repository=repo,
            created_at="2026-04-07T10:00:00Z",
            title="Add idempotent charge capture",
            changed_files=["src/payments/capture.py"],
        ),
        _pr_event(
            "cls-func-mixed",
            author="eng-class",
            repository=repo,
            created_at="2026-04-07T14:00:00Z",
            title="Draft: support partial refund with regression test",
            changed_files=["src/payments/refund.py", "tests/test_refund.py", "docs/refunds.md"],
        ),
        _pr_event(
            "cls-func-cfg",
            author="eng-class",
            repository=repo,
            created_at="2026-04-08T11:00:00Z",
            title="Tune payment gateway timeout configuration",
            changed_files=["src/payments/gateway_config.py", "config/gateway_timeouts.yaml"],
        ),
        _pr_event(
            "cls-excl-docs",
            author="eng-class",
            repository=repo,
            created_at="2026-04-08T12:00:00Z",
            title="docs: clarify webhook runbook",
            changed_files=["README.md", "docs/webhooks.md"],
        ),
        _pr_event(
            "cls-excl-tests",
            author="eng-class",
            repository=repo,
            created_at="2026-04-08T13:00:00Z",
            title="test: add webhook signature unit tests",
            changed_files=["tests/test_webhooks.py", "tests/conftest.py"],
        ),
        _pr_event(
            "cls-excl-deps",
            author="eng-class",
            repository=repo,
            created_at="2026-04-08T15:00:00Z",
            title="chore(deps): bump httpx from 0.27.0 to 0.27.2",
            changed_files=["uv.lock", "requirements.txt"],
        ),
        _pr_event(
            "cls-excl-release",
            author="eng-class",
            repository=repo,
            created_at="2026-04-08T16:00:00Z",
            title="chore(release): v1.8.0",
            changed_files=["CHANGELOG.md", "VERSION"],
        ),
        # --- eng-ambig: 2 functional + 2 unknown metadata (null & omitted) + 1 empty list ---
        _pr_event(
            "amb-func-1",
            author="eng-ambig",
            repository=repo,
            created_at="2026-04-07T10:00:00Z",
            title="Implement retry jitter",
            changed_files=["src/payments/retry.py"],
        ),
        _pr_event(
            "amb-func-2",
            author="eng-ambig",
            repository=repo,
            created_at="2026-04-07T11:00:00Z",
            title="Wire retry policy",
            changed_files=["src/payments/client.py"],
        ),
        {
            "id": "amb-null-files",
            "author": "eng-ambig",
            "repository": repo,
            "created_at": "2026-04-08T10:00:00Z",
            "title": "Update payment flow",
            "changed_files": None,
        },
        _pr_event(
            "amb-omitted-files",
            author="eng-ambig",
            repository=repo,
            created_at="2026-04-08T12:00:00Z",
            title="Adjust settlement batch",
            include_changed_files_key=False,
        ),
        _pr_event(
            "amb-empty-files",
            author="eng-ambig",
            repository=repo,
            created_at="2026-04-08T14:00:00Z",
            title="Empty touch PR",
            changed_files=[],
        ),
        # --- eng-rollout: mechanical rollout only ---
        _pr_event(
            "roll-1",
            author="eng-rollout",
            repository=repo,
            created_at="2026-04-07T10:00:00Z",
            title="chore(rollout): mechanical rollout of generated schema stubs",
            changed_files=["generated/payment_schema.gen.py"],
        ),
    ]

    ev_src = ws.write_json(
        "events.json",
        {
            "events": events,
            "coverage": _make_full_coverage(
                logins,
                [repo],
                "2026-04-06T00:00:00Z",
                "2026-04-11T00:00:00Z",
            ),
        },
    )

    rep = ws.run_report_json(
        [
            "--refresh",
            "--days",
            "5",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-04-11T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(ev_src),
        ]
    )

    # Engineer Classified: 3 functional (2 on Apr 7 -> 1 qualifying day; 1 on Apr 8), 4 excluded
    tp_clean = _get_throughput(_find_profile(rep, eng_clean.name))
    assert tp_clean["status"] == "complete"
    assert tp_clean["functional_prs"] == 3
    assert tp_clean["qualifying_days"] == 1
    assert tp_clean["qualifying_prs"] == 2
    assert tp_clean["active_days"] == 2
    counts_clean = tp_clean["classification_counts"]
    assert _classification_bucket(counts_clean, "functional") == 3
    assert _classification_bucket(counts_clean, "ambiguous") == 0
    assert sum(counts_clean.values()) == 7

    # Engineer Ambiguous: 2 functional, >=2 ambiguous (null & omitted metadata must be ambiguous;
    # empty file list must never become functional)
    tp_ambig = _get_throughput(_find_profile(rep, eng_ambig.name))
    assert tp_ambig["status"] == "complete"
    assert tp_ambig["functional_prs"] == 2
    assert tp_ambig["qualifying_days"] == 1
    counts_ambig = tp_ambig["classification_counts"]
    assert _classification_bucket(counts_ambig, "functional") == 2
    ambig_count = _classification_bucket(counts_ambig, "ambiguous")
    assert ambig_count >= 2, (
        f"Expected null/omitted changed_files PRs to be visibly classified as ambiguous, "
        f"got classification_counts={counts_ambig!r}"
    )
    assert sum(counts_ambig.values()) == 5

    # Engineer Rollout: mechanical rollout excluded from functional output while accounted in counts
    tp_roll = _get_throughput(_find_profile(rep, eng_rollout.name))
    assert tp_roll["status"] == "complete"
    assert tp_roll["functional_prs"] == 0
    assert tp_roll["qualifying_days"] == 0
    assert _classification_bucket(tp_roll["classification_counts"], "functional") == 0
    assert sum(tp_roll["classification_counts"].values()) == 1


def test_timezone_dst_boundaries_and_partial_current_day_exclusion(tmp_path: Path) -> None:
    """INV-4 (Authority: Normative).

    Cites: task.txt#L4,L6; validator@cdb8b50a0b02e2c1.
    Window setup:
      - Timezone: `America/New_York` (US DST spring-forward on Sunday 2026-03-08 02:00 EST -> 03:00 EDT).
      - `--as-of 2026-03-11T14:30:00-04:00` (Wednesday afternoon; 2026-03-11 is partial current day).
      - `--days 7` => 7 completed local calendar days: 2026-03-04 (Wed, EST -05:00) through
        2026-03-10 (Tue, EDT -04:00).
      - Exact UTC span of completed local days: `[2026-03-04T05:00:00Z, 2026-03-11T04:00:00Z)`
        (167 hours, NOT 168 hours).
    Events tested:
      1. `2026-03-04T04:30:00Z` == `2026-03-03T23:30:00-05:00` -> BEFORE window (excluded;
         catches `end_utc - 7*24h` DST off-by-one-hour bug).
      2. `2026-03-04T05:15:00Z` == `2026-03-04T00:15:00-05:00` -> INSIDE Wed Mar 4 (counted).
      3. `2026-03-09T15:00:00-04:00` (`19:00Z`) and `2026-03-10T03:30:00Z` (`2026-03-09T23:30:00-04:00`)
         -> BOTH fall on Monday 2026-03-09 local time => 2 PRs on Mar 9 => 1 qualifying day
         (catches UTC-date bucketing bug that splits them into Mar 9 and Mar 10).
      4. `2026-03-11T10:15:00-04:00` -> INSIDE partial current day 2026-03-11 (excluded).
    Coverage boundary check:
      - First run uses UTC-midnight truncated receipt ending at `2026-03-11T00:00:00Z`
        (missing `[20:00, 24:00)` EDT of 2026-03-10) -> must be `status == "incomplete"`, rates null.
      - Second run uses exact converted local boundary `[2026-03-04T05:00:00Z, 2026-03-11T04:00:00Z)`
        -> must turn `status == "complete"`, `functional_prs == 3`, `qualifying_days == 1`.
    """
    ws = AscendWorkspace(tmp_path)
    eng = SyntheticMember(name="Engineer Timezone", github="eng-tz")
    eng_late_start = SyntheticMember(name="Engineer LateStartCov", github="eng-tz-start")
    ws.add_member(eng)
    ws.add_member(eng_late_start)

    repo = "acme-synth/scheduler"
    tp_cfg = ws.write_json(
        "tp_cfg.json",
        {
            "repositories": [repo],
            "identities": {
                "eng-tz": ["eng-tz"],
                "eng-tz-start": ["eng-tz-start"],
            },
            "calendars": {
                "eng-tz": {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-03-01",
                    "covered_until": "2026-03-31",
                    "pto_dates": [],
                    "holiday_dates": [],
                },
                "eng-tz-start": {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-03-01",
                    "covered_until": "2026-03-31",
                    "pto_dates": [],
                    "holiday_dates": [],
                },
            },
        },
    )

    events = [
        _pr_event(
            "tz-before-window-dst",
            author="eng-tz",
            repository=repo,
            created_at="2026-03-04T04:30:00Z",  # 2026-03-03 23:30 EST (outside)
        ),
        _pr_event(
            "tz-mar4-early",
            author="eng-tz",
            repository=repo,
            created_at="2026-03-04T05:15:00Z",  # 2026-03-04 00:15 EST (inside: 1 PR on Mar 4)
        ),
        _pr_event(
            "tz-mar9-afternoon",
            author="eng-tz",
            repository=repo,
            created_at="2026-03-09T15:00:00-04:00",  # Mon Mar 9 EDT
        ),
        _pr_event(
            "tz-mar9-late-utc-next-day",
            author="eng-tz",
            repository=repo,
            created_at="2026-03-10T03:30:00Z",  # 2026-03-09 23:30 EDT (same local Mon Mar 9!)
        ),
        _pr_event(
            "tz-partial-today-1",
            author="eng-tz",
            repository=repo,
            created_at="2026-03-11T09:00:00-04:00",  # Partial current day Mar 11 (excluded)
        ),
        _pr_event(
            "tz-partial-today-2",
            author="eng-tz",
            repository=repo,
            created_at="2026-03-11T10:15:00-04:00",  # Partial current day Mar 11 (excluded)
        ),
    ]

    # 1) Truncated at UTC midnight end (eng-tz) or 1h late start on Mar 4 EST (eng-tz-start)
    truncated_src = ws.write_json(
        "events_truncated_utc.json",
        {
            "events": events,
            "coverage": [
                *_make_full_coverage(
                    ["eng-tz"],
                    [repo],
                    "2026-03-04T05:00:00Z",
                    "2026-03-11T00:00:00Z",
                ),
                *_make_full_coverage(
                    ["eng-tz-start"],
                    [repo],
                    "2026-03-04T06:00:00Z",
                    "2026-03-11T04:00:00Z",
                ),
            ],
        },
    )
    rep_trunc = ws.run_report_json(
        [
            "--refresh",
            "--days",
            "7",
            "--timezone",
            "America/New_York",
            "--as-of",
            "2026-03-11T14:30:00-04:00",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(truncated_src),
        ]
    )
    for trunc_member in (eng, eng_late_start):
        tp_trunc = _get_throughput(_find_profile(rep_trunc, trunc_member.name))
        assert tp_trunc["status"] == "incomplete", (
            f"Truncated local-boundary receipt for {trunc_member.name} must be incomplete"
        )
        for rate_key in RATE_KEYS:
            assert tp_trunc[rate_key] is None

    # 2) Exact UTC equivalent of completed local days [2026-03-04 00:00 EST, 2026-03-11 00:00 EDT)
    exact_src = ws.write_json(
        "events_exact_local_bounds.json",
        {
            "events": events,
            "coverage": _make_full_coverage(
                ["eng-tz", "eng-tz-start"],
                [repo],
                "2026-03-04T05:00:00Z",
                "2026-03-11T04:00:00Z",
            ),
        },
    )
    rep_exact = ws.run_report_json(
        [
            "--refresh",
            "--days",
            "7",
            "--timezone",
            "America/New_York",
            "--as-of",
            "2026-03-11T14:30:00-04:00",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(exact_src),
        ]
    )
    tp_exact = _get_throughput(_find_profile(rep_exact, eng.name))
    assert tp_exact["status"] == "complete"
    assert tp_exact["functional_prs"] == 3  # 1 on Mar 4 + 2 on Mar 9
    assert tp_exact["active_days"] == 2
    _assert_rate_matches(tp_exact["mean_per_active_day"], 1.5, label="mean_per_active_day")
    assert tp_exact["qualifying_days"] == 1  # Mon Mar 9 has 2 PRs
    assert tp_exact["qualifying_prs"] == 2
    _assert_rate_matches(tp_exact["mean_per_coding_day"], 2.0, label="mean_per_coding_day")
    _assert_rate_matches(tp_exact["median_per_coding_day"], 2.0, label="median_per_coding_day")
    # 5 weekdays in [Mar 4 Wed .. Mar 10 Tue]: Wed 4, Thu 5, Fri 6, Mon 9, Tue 10
    assert tp_exact["scheduled_days"] == 5
    assert tp_exact["scheduled_functional_prs"] == 3
    assert tp_exact["off_schedule_functional_prs"] == 0
    _assert_rate_matches(tp_exact["mean_per_scheduled_workday"], 0.6, label="mean_per_scheduled_workday")


def _expand_daily_pr_plan(
    prefix: str, author: str, repository: str, plan: list[tuple[str, int]]
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for day_str, count in plan:
        for idx in range(count):
            records.append(
                _pr_event(
                    f"{prefix}-{day_str}-{idx}",
                    author=author,
                    repository=repository,
                    created_at=f"{day_str}T{10 + idx:02d}:00:00Z",
                )
            )
    return records


def test_scheduled_workday_rate_pto_holidays_tenure_off_schedule_and_calendar_gaps(
    tmp_path: Path,
) -> None:
    """INV-5 (Authority: Normative).

    Cites: task.txt#L5; ANALYSIS_STANDARD.md#0.4,1.5-Gate-6; validator@cdb8b50a0b02e2c1;
    validator@04561a12bc303bf4.
    Window: 14 completed UTC days [2026-04-06 (Mon) .. 2026-04-19 (Sun)], as-of 2026-04-20T12:00:00Z.
      1. `Engineer Schedule` (`eng-sched`):
         - `employed_from = 2026-04-08` (pre-hire Mon Apr 6 & Tue Apr 7 excluded).
         - `holiday_dates = [2026-04-10]` (Fri), `pto_dates = [2026-04-15]` (Wed).
         - Eligible scheduled workdays = Apr 8, 9, 13, 14, 16, 17 => `scheduled_days == 6`
           (Apr 13, 16, 17 have 0 PRs and MUST NOT be inferred as PTO).
         - On-schedule PRs: Apr 8 (2), Apr 9 (1), Apr 14 (6) => `scheduled_functional_prs == 9`,
           `mean_per_scheduled_workday == 9 / 6 == 1.5`.
         - Off-schedule PRs: Apr 10 holiday (1), Apr 11 Sat (2), Apr 15 PTO (3)
           => `off_schedule_functional_prs == 6` (excluded from scheduled numerator & denominator,
           even though worked!).
         - Coding/active stats include off-schedule PRs: `functional_prs == 15`, `active_days == 6`,
           `mean_per_active_day == 2.5`; qualifying days [2, 2, 3, 6] => `qualifying_days == 4`,
           `qualifying_prs == 13`, `mean_per_coding_day == 3.25`, `median_per_coding_day == 2.5`.
      2. `Engineer Departed` (`eng-end`):
         - `employed_from = 2025-01-01`, `employed_until = 2026-04-09` (inclusive: Mon 6..Thu 9 => 4 days).
         - 2 PRs on Mon Apr 6 + 2 PRs on Thu Apr 9 => `scheduled_days == 4`, `scheduled_functional_prs == 4`,
           `mean_per_scheduled_workday == 1.0`.
      3. `Engineer PartialCal` (`eng-partcal`) & `Engineer NoCal` (`eng-nocal`):
         - Complete PR coverage (2 PRs on Apr 7 + 4 PRs on Apr 8 => coding mean 3.0, active mean 3.0),
           while calendar coverage covers only Week 1 (`covered_until = 2026-04-12`) or is missing.
         - Must suppress ONLY `mean_per_scheduled_workday` (`None`), preserve coding/active rates,
           and visibly disclose the calendar coverage gap in `profile.throughput.coverage`.
    """
    ws = AscendWorkspace(tmp_path)
    m_sched = SyntheticMember(name="Engineer Schedule", github="eng-sched")
    m_end = SyntheticMember(name="Engineer Departed", github="eng-end")
    m_partcal = SyntheticMember(name="Engineer PartialCal", github="eng-partcal")
    m_nocal = SyntheticMember(name="Engineer NoCal", github="eng-nocal")
    for member in (m_sched, m_end, m_partcal, m_nocal):
        ws.add_member(member)

    repo = "acme-synth/workflow"
    logins = ["eng-sched", "eng-end", "eng-partcal", "eng-nocal"]
    tp_cfg = ws.write_json(
        "tp_cfg.json",
        {
            "repositories": [repo],
            "identities": {login: [login] for login in logins},
            "calendars": {
                "eng-sched": {
                    "employed_from": "2026-04-08",
                    "covered_from": "2026-04-01",
                    "covered_until": "2026-04-30",
                    "pto_dates": ["2026-04-15"],
                    "holiday_dates": ["2026-04-10"],
                },
                "eng-end": {
                    "employed_from": "2025-01-01",
                    "employed_until": "2026-04-09",
                    "covered_from": "2026-04-01",
                    "covered_until": "2026-04-30",
                    "pto_dates": [],
                    "holiday_dates": [],
                },
                "eng-partcal": {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-04-06",
                    "covered_until": "2026-04-12",  # Uncovered second week [Apr 13..Apr 19]
                    "pto_dates": [],
                    "holiday_dates": [],
                },
                # eng-nocal intentionally omitted from calendars
            },
        },
    )

    events: list[dict[str, Any]] = [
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
        *_expand_daily_pr_plan(
            "partcal", "eng-partcal", repo, [("2026-04-07", 2), ("2026-04-08", 4)]
        ),
        *_expand_daily_pr_plan("nocal", "eng-nocal", repo, [("2026-04-07", 2), ("2026-04-08", 4)]),
    ]

    ev_src = ws.write_json(
        "events.json",
        {
            "events": events,
            "coverage": _make_full_coverage(
                logins,
                [repo],
                "2026-04-06T00:00:00Z",
                "2026-04-20T00:00:00Z",
            ),
        },
    )

    rep = ws.run_report_json(
        [
            "--refresh",
            "--days",
            "14",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-04-20T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(ev_src),
        ]
    )

    # 1) Full schedule with ramp + PTO + holiday + weekend work + inactive weekdays
    tp_sched = _get_throughput(_find_profile(rep, m_sched.name))
    assert tp_sched["status"] == "complete"
    assert not _coverage_discloses_gap(tp_sched["coverage"]), (
        f"Unexpected gap flag on fully covered engineer: {tp_sched['coverage']!r}"
    )
    assert tp_sched["scheduled_days"] == 6
    assert tp_sched["scheduled_functional_prs"] == 9
    assert tp_sched["off_schedule_functional_prs"] == 6
    _assert_rate_matches(tp_sched["mean_per_scheduled_workday"], 1.5, label="mean_per_scheduled_workday")
    assert tp_sched["functional_prs"] == 15
    assert tp_sched["active_days"] == 6
    _assert_rate_matches(tp_sched["mean_per_active_day"], 2.5, label="mean_per_active_day")
    assert tp_sched["qualifying_days"] == 4
    assert tp_sched["qualifying_prs"] == 13
    _assert_rate_matches(tp_sched["mean_per_coding_day"], 3.25, label="mean_per_coding_day")
    _assert_rate_matches(tp_sched["median_per_coding_day"], 2.5, label="median_per_coding_day")

    # 2) Inclusive `employed_until`
    tp_end = _get_throughput(_find_profile(rep, m_end.name))
    assert tp_end["status"] == "complete"
    assert tp_end["scheduled_days"] == 4
    assert tp_end["scheduled_functional_prs"] == 4
    assert tp_end["off_schedule_functional_prs"] == 0
    _assert_rate_matches(tp_end["mean_per_scheduled_workday"], 1.0, label="employed_until_rate")

    # 3) Partial & missing calendar coverage: suppress ONLY scheduled rate, disclose gap, keep PR rates
    for gap_member in (m_partcal, m_nocal):
        tp_gap = _get_throughput(_find_profile(rep, gap_member.name))
        assert tp_gap["mean_per_scheduled_workday"] is None, (
            f"Purported PTO-adjusted scheduled rate must be suppressed for {gap_member.name}"
        )
        assert tp_gap["functional_prs"] == 6
        assert tp_gap["qualifying_days"] == 2
        assert tp_gap["qualifying_prs"] == 6
        _assert_rate_matches(tp_gap["mean_per_coding_day"], 3.0, label=f"{gap_member.name}.coding_mean")
        _assert_rate_matches(
            tp_gap["median_per_coding_day"], 3.0, label=f"{gap_member.name}.coding_median"
        )
        _assert_rate_matches(tp_gap["mean_per_active_day"], 3.0, label=f"{gap_member.name}.active_mean")
        assert tp_gap["coverage"] != tp_sched["coverage"], (
            f"Missing/partial calendar coverage must be disclosed in coverage for {gap_member.name}"
        )
        assert _coverage_discloses_gap(tp_gap["coverage"]), (
            f"Expected coverage gap disclosure for {gap_member.name}, got {tp_gap['coverage']!r}"
        )


def test_coverage_states_zero_pr_vs_incomplete_and_standing_suppression(tmp_path: Path) -> None:
    """INV-6 (Authority: Normative).

    Cites: task.txt#L3,L6; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4.
    Cohort of 4 engineers over 5 completed weekdays [2026-04-06 .. 2026-04-10]:
      - `Engineer FullActive`: complete coverage, 4 PRs across 2 days -> complete + valid rates.
      - `Engineer ValidZero`: complete coverage, 0 PRs -> `status == "complete"`,
        `functional_prs == 0`, `qualifying_days == 0`, `active_days == 0`,
        `mean_per_coding_day is None`, `median_per_coding_day is None`,
        `mean_per_active_day is None` (zero denominators), AND
        `mean_per_scheduled_workday == 0.0` (observed zero over 5 scheduled days).
      - `Engineer PartialCov`: receipt with `status: "partial"` -> `status == "incomplete"`,
        ALL rates `None` (never `0.0`), gap disclosed, comparative throughput standing suppressed.
      - `Engineer FailedCov`: receipt with `status: "failed"` -> `status == "incomplete"`,
        ALL rates `None` (never `0.0`), gap disclosed, comparative throughput standing suppressed.
    """
    ws = AscendWorkspace(tmp_path)
    m_active = SyntheticMember(name="Engineer FullActive", github="eng-full", level="Senior")
    m_zero = SyntheticMember(name="Engineer ValidZero", github="eng-zero", level="Senior")
    m_partial = SyntheticMember(name="Engineer PartialCov", github="eng-partial", level="Senior")
    m_failed = SyntheticMember(name="Engineer FailedCov", github="eng-failed", level="Senior")
    for member in (m_active, m_zero, m_partial, m_failed):
        ws.add_member(member)

    repo = "acme-synth/catalog"
    logins = ["eng-full", "eng-zero", "eng-partial", "eng-failed"]
    tp_cfg = ws.write_json(
        "tp_cfg.json",
        {
            "repositories": [repo],
            "identities": {login: [login] for login in logins},
            "calendars": {
                login: {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-04-01",
                    "covered_until": "2026-04-30",
                    "pto_dates": [],
                    "holiday_dates": [],
                }
                for login in logins
            },
        },
    )

    ev_src = ws.write_json(
        "events.json",
        {
            "events": [
                _pr_event(
                    "full-1",
                    author="eng-full",
                    repository=repo,
                    created_at="2026-04-06T10:00:00Z",
                ),
                _pr_event(
                    "full-2",
                    author="eng-full",
                    repository=repo,
                    created_at="2026-04-06T14:00:00Z",
                ),
                _pr_event(
                    "full-3",
                    author="eng-full",
                    repository=repo,
                    created_at="2026-04-08T10:00:00Z",
                ),
                _pr_event(
                    "full-4",
                    author="eng-full",
                    repository=repo,
                    created_at="2026-04-08T14:00:00Z",
                ),
                # Partial engineer even has 1 observed PR, yet incomplete window must suppress rates
                _pr_event(
                    "part-1",
                    author="eng-partial",
                    repository=repo,
                    created_at="2026-04-07T11:00:00Z",
                ),
            ],
            "coverage": [
                *_make_full_coverage(
                    ["eng-full", "eng-zero"],
                    [repo],
                    "2026-04-06T00:00:00Z",
                    "2026-04-11T00:00:00Z",
                    status="complete",
                ),
                *_make_full_coverage(
                    ["eng-partial"],
                    [repo],
                    "2026-04-06T00:00:00Z",
                    "2026-04-11T00:00:00Z",
                    status="partial",
                ),
                *_make_full_coverage(
                    ["eng-failed"],
                    [repo],
                    "2026-04-06T00:00:00Z",
                    "2026-04-11T00:00:00Z",
                    status="failed",
                ),
            ],
        },
    )

    rep = ws.run_report_json(
        [
            "--refresh",
            "--days",
            "5",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-04-11T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(ev_src),
        ]
    )

    # Valid zero-PR window: complete status + 0.0 scheduled rate + null zero-denominator coding/active rates
    tp_zero = _get_throughput(_find_profile(rep, m_zero.name))
    assert tp_zero["status"] == "complete"
    assert tp_zero["functional_prs"] == 0
    assert tp_zero["qualifying_days"] == 0
    assert tp_zero["qualifying_prs"] == 0
    assert tp_zero["active_days"] == 0
    assert tp_zero["scheduled_days"] == 5
    assert tp_zero["scheduled_functional_prs"] == 0
    assert tp_zero["off_schedule_functional_prs"] == 0
    assert tp_zero["mean_per_coding_day"] is None
    assert tp_zero["median_per_coding_day"] is None
    assert tp_zero["mean_per_active_day"] is None
    _assert_rate_matches(
        tp_zero["mean_per_scheduled_workday"], 0.0, label="valid_zero_scheduled_rate"
    )

    # Incomplete (partial / failed): non-complete status, ALL rates null (never 0.0), standing suppressed
    for inc_member in (m_partial, m_failed):
        prof_inc = _find_profile(rep, inc_member.name)
        tp_inc = _get_throughput(prof_inc)
        assert tp_inc["status"] == "incomplete", (
            f"Expected status='incomplete' for {inc_member.name}, got {tp_inc['status']!r}"
        )
        for rate_key in RATE_KEYS:
            assert tp_inc[rate_key] is None, (
                f"Incomplete coverage must suppress {rate_key} to None for {inc_member.name}, "
                f"got {tp_inc[rate_key]!r}"
            )
        assert _coverage_discloses_gap(tp_inc["coverage"]), (
            f"Expected incomplete coverage disclosure for {inc_member.name}: {tp_inc['coverage']!r}"
        )
        standing = prof_inc.get("standing")
        if isinstance(standing, dict):
            for st_key, st_val in standing.items():
                if "throughput" in st_key.lower() or "coding_day" in st_key.lower():
                    assert st_val is None, (
                        f"Incomplete coverage must suppress throughput standing ({st_key}={st_val!r})"
                    )


def test_incremental_refresh_stale_window_and_overlapping_receipt_stitching_sequence(
    tmp_path: Path,
) -> None:
    """INV-7 (Authority: Normative).

    Cites: task.txt#L3; validator@cdb8b50a0b02e2c1; validator@04561a12bc303bf4.
    Stateful sequence across persisted receipts in isolated `~/.ascend`:
      - Step 1: Refresh at `2026-03-07T12:00:00Z` (`--days 5`, window `[Mar 2, Mar 7)`) with
        complete receipt `[Mar 2, Mar 7)` containing `pr-mar5-a`, `pr-mar5-b` (2 on Mar 5) and
        `pr-mar6-shared` (1 on Mar 6). Result: `status == "complete"`, `functional_prs == 3`.
      - Step 2: Advance `--as-of` to `2026-03-10T12:00:00Z` (`--days 5`, window `[Mar 5, Mar 10)`)
        WITHOUT refreshing `[Mar 7, Mar 10)`. A newer render time over an uncovered interval
        cannot prove freshness -> `status != "complete"` (`"incomplete"`), all rates `None`.
      - Step 3: Refresh at `2026-03-10T12:00:00Z` (`--days 5`, window `[Mar 5, Mar 10)`) with
        overlapping receipt `[Mar 6, Mar 10)` (note: does NOT re-cover Mar 5 by itself; must
        stitch with persisted `[Mar 2, Mar 7)`) re-delivering `pr-mar6-shared` plus new
        `pr-mar9-a`, `pr-mar9-b` on Mar 9.
        Expected over `[Mar 5, Mar 10)`: `status == "complete"`, `functional_prs == 5`
        (2 on Mar 5 + 1 on Mar 6 + 2 on Mar 9), `qualifying_days == 2` (Mar 5 and Mar 9;
        if `pr-mar6-shared` were summed twice, Mar 6 would falsely qualify as 2 PRs!).
      - Step 4: Repeat identical Step 3 refresh -> idempotent (`functional_prs == 5`,
        `qualifying_days == 2`).
    """
    ws = AscendWorkspace(tmp_path)
    eng = SyntheticMember(name="Engineer Sequence", github="eng-seq")
    ws.add_member(eng)

    repo = "acme-synth/pipeline"
    tp_cfg = ws.write_json(
        "tp_cfg.json",
        {
            "repositories": [repo],
            "identities": {"eng-seq": ["eng-seq"]},
            "calendars": {
                "eng-seq": {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-03-01",
                    "covered_until": "2026-03-31",
                    "pto_dates": [],
                    "holiday_dates": [],
                }
            },
        },
    )

    batch1 = ws.write_json(
        "batch1.json",
        {
            "events": [
                _pr_event(
                    "pr-mar5-a",
                    author="eng-seq",
                    repository=repo,
                    created_at="2026-03-05T10:00:00Z",
                ),
                _pr_event(
                    "pr-mar5-b",
                    author="eng-seq",
                    repository=repo,
                    created_at="2026-03-05T14:00:00Z",
                ),
                _pr_event(
                    "pr-mar6-shared",
                    author="eng-seq",
                    repository=repo,
                    created_at="2026-03-06T11:00:00Z",
                ),
            ],
            "coverage": _make_full_coverage(
                ["eng-seq"],
                [repo],
                "2026-03-02T00:00:00Z",
                "2026-03-07T00:00:00Z",
            ),
        },
    )

    # Step 1: Initial refresh covering [Mar 2, Mar 7)
    rep1 = ws.run_report_json(
        [
            "--refresh",
            "--days",
            "5",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-03-07T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(batch1),
        ]
    )
    tp1 = _get_throughput(_find_profile(rep1, eng.name))
    assert tp1["status"] == "complete"
    assert tp1["functional_prs"] == 3
    assert tp1["qualifying_days"] == 1

    # Step 2: Stale render at newer --as-of [Mar 5, Mar 10) without covering [Mar 7, Mar 10)
    rep2_no_refresh = ws.run_report_json(
        [
            "--days",
            "5",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-03-10T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
        ]
    )
    tp2_no_refresh = _get_throughput(_find_profile(rep2_no_refresh, eng.name))
    assert tp2_no_refresh["status"] != "complete", (
        "Advancing --as-of into uncovered [Mar 7, Mar 10) without refresh must not be complete"
    )
    for rate_key in RATE_KEYS:
        assert tp2_no_refresh[rate_key] is None

    # Also verify `--refresh` with the stale batch1 receipt at newer --as-of stays incomplete
    rep2_stale_src = ws.run_report_json(
        [
            "--refresh",
            "--days",
            "5",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-03-10T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(batch1),
        ]
    )
    tp2_stale = _get_throughput(_find_profile(rep2_stale_src, eng.name))
    assert tp2_stale["status"] == "incomplete"
    for rate_key in RATE_KEYS:
        assert tp2_stale[rate_key] is None

    # Step 3: Overlapping receipt [Mar 6, Mar 10) stitches with persisted [Mar 2, Mar 7)
    batch2 = ws.write_json(
        "batch2.json",
        {
            "events": [
                _pr_event(
                    "pr-mar6-shared",
                    author="eng-seq",
                    repository=repo,
                    created_at="2026-03-06T11:00:00Z",
                ),
                _pr_event(
                    "pr-mar9-a",
                    author="eng-seq",
                    repository=repo,
                    created_at="2026-03-09T10:00:00Z",
                ),
                _pr_event(
                    "pr-mar9-b",
                    author="eng-seq",
                    repository=repo,
                    created_at="2026-03-09T16:00:00Z",
                ),
            ],
            "coverage": _make_full_coverage(
                ["eng-seq"],
                [repo],
                "2026-03-06T00:00:00Z",
                "2026-03-10T00:00:00Z",
            ),
        },
    )
    for step_label in ("stitch", "idempotent-repeat"):
        rep3 = ws.run_report_json(
            [
                "--refresh",
                "--days",
                "5",
                "--timezone",
                "UTC",
                "--as-of",
                "2026-03-10T12:00:00Z",
                "--throughput-config",
                str(tp_cfg),
                "--event-source",
                str(batch2),
            ]
        )
        tp3 = _get_throughput(_find_profile(rep3, eng.name))
        assert tp3["status"] == "complete", f"Failed on {step_label}: {tp3}"
        assert tp3["functional_prs"] == 5, f"Overlapping PR double-counted on {step_label}"
        assert tp3["active_days"] == 3
        assert tp3["qualifying_days"] == 2
        assert tp3["qualifying_prs"] == 4
        _assert_rate_matches(tp3["mean_per_coding_day"], 2.0, label=f"{step_label}.coding_mean")
        _assert_rate_matches(tp3["median_per_coding_day"], 2.0, label=f"{step_label}.coding_median")


def test_identity_aliases_and_allowed_repository_scoping(tmp_path: Path) -> None:
    """INV-8 (Authority: Normative).

    Cites: task.txt#L2,L5-L6; ANALYSIS_STANDARD.md#4; validator@cdb8b50a0b02e2c1.
    Falsifier:
      - PR authored by explicit alias `eng-aliased-alt` on an allowed repo fails to join
        with primary `eng-aliased` on the same day (`qualifying_days` misses the combined day).
      - PR authored by `eng-aliased` or `eng-aliased-alt` in unconfigured private repo
        `personal-sandbox/private-notes` leaks into team numbers.
      - PR authored by unmapped `stranger-account` on an allowed repo is attributed to any member.
      - Missing/failed coverage on an alias for an allowed repo still reports `status == "complete"`.
    """
    ws = AscendWorkspace(tmp_path)
    m_alias = SyntheticMember(name="Engineer Aliased", github="eng-aliased")
    m_peer = SyntheticMember(name="Engineer Peer", github="eng-peer")
    ws.add_member(m_alias)
    ws.add_member(m_peer)

    repo_a = "acme-synth/api"
    repo_b = "acme-synth/worker"
    private_repo = "personal-sandbox/private-notes"

    tp_cfg = ws.write_json(
        "tp_cfg.json",
        {
            "repositories": [repo_a, repo_b],
            "identities": {
                "eng-aliased": ["eng-aliased", "eng-aliased-alt"],
                "eng-peer": ["eng-peer"],
            },
            "calendars": {
                "eng-aliased": {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-04-01",
                    "covered_until": "2026-04-30",
                    "pto_dates": [],
                    "holiday_dates": [],
                },
                "eng-peer": {
                    "employed_from": "2025-01-01",
                    "covered_from": "2026-04-01",
                    "covered_until": "2026-04-30",
                    "pto_dates": [],
                    "holiday_dates": [],
                },
            },
        },
    )

    events = [
        # Primary opens 1 PR on repo_a and alias opens 1 PR on repo_b on 2026-04-07 -> together 2 PRs!
        _pr_event(
            "al-1",
            author="eng-aliased",
            repository=repo_a,
            created_at="2026-04-07T10:00:00Z",
        ),
        _pr_event(
            "al-2",
            author="eng-aliased-alt",
            repository=repo_b,
            created_at="2026-04-07T15:00:00Z",
        ),
        # Out-of-scope private repo work by both primary and alias -> MUST be ignored
        _pr_event(
            "priv-1",
            author="eng-aliased",
            repository=private_repo,
            created_at="2026-04-08T11:00:00Z",
        ),
        _pr_event(
            "priv-2",
            author="eng-aliased-alt",
            repository=private_repo,
            created_at="2026-04-08T12:00:00Z",
        ),
        # Unknown non-roster author on allowed repo -> MUST NOT attribute to anyone
        _pr_event(
            "stranger-1",
            author="external-contributor",
            repository=repo_a,
            created_at="2026-04-07T16:00:00Z",
        ),
    ]

    # Case 1: Alias missing coverage on repo_b -> must be incomplete for Engineer Aliased
    partial_alias_src = ws.write_json(
        "events_alias_gap.json",
        {
            "events": events,
            "coverage": [
                *_make_full_coverage(
                    ["eng-aliased", "eng-peer"],
                    [repo_a, repo_b],
                    "2026-04-06T00:00:00Z",
                    "2026-04-11T00:00:00Z",
                ),
                {
                    "login": "eng-aliased-alt",
                    "repository": repo_a,
                    "from": "2026-04-06T00:00:00Z",
                    "until": "2026-04-11T00:00:00Z",
                    "status": "complete",
                },
                {
                    "login": "eng-aliased-alt",
                    "repository": repo_b,
                    "from": "2026-04-06T00:00:00Z",
                    "until": "2026-04-11T00:00:00Z",
                    "status": "failed",
                },
            ],
        },
    )
    rep_gap = ws.run_report_json(
        [
            "--refresh",
            "--days",
            "5",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-04-11T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(partial_alias_src),
        ]
    )
    tp_alias_gap = _get_throughput(_find_profile(rep_gap, m_alias.name))
    assert tp_alias_gap["status"] == "incomplete"
    for rate_key in RATE_KEYS:
        assert tp_alias_gap[rate_key] is None

    # Peer had complete coverage and 0 PRs (stranger-1 must not pollute peer)
    tp_peer = _get_throughput(_find_profile(rep_gap, m_peer.name))
    assert tp_peer["status"] == "complete"
    assert tp_peer["functional_prs"] == 0

    # Case 2: Complete coverage for primary + alias across allowed repos (no receipt needed for private_repo)
    ws_full = AscendWorkspace(tmp_path / "full_alias_run")
    ws_full.add_member(m_alias)
    ws_full.add_member(m_peer)
    full_alias_src = ws_full.write_json(
        "events_alias_full.json",
        {
            "events": events,
            "coverage": _make_full_coverage(
                ["eng-aliased", "eng-aliased-alt", "eng-peer"],
                [repo_a, repo_b],
                "2026-04-06T00:00:00Z",
                "2026-04-11T00:00:00Z",
            ),
        },
    )
    rep_full = ws_full.run_report_json(
        [
            "--refresh",
            "--days",
            "5",
            "--timezone",
            "UTC",
            "--as-of",
            "2026-04-11T12:00:00Z",
            "--throughput-config",
            str(tp_cfg),
            "--event-source",
            str(full_alias_src),
        ]
    )
    tp_alias_full = _get_throughput(_find_profile(rep_full, m_alias.name))
    assert tp_alias_full["status"] == "complete"
    assert tp_alias_full["functional_prs"] == 2
    assert tp_alias_full["qualifying_days"] == 1
    assert tp_alias_full["qualifying_prs"] == 2
    assert tp_alias_full["scheduled_days"] == 5
    assert tp_alias_full["scheduled_functional_prs"] == 2
    assert tp_alias_full["off_schedule_functional_prs"] == 0
    _assert_rate_matches(tp_alias_full["mean_per_scheduled_workday"], 0.4, label="alias_scheduled_rate")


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

    calendar = {
        "employed_from": "2025-01-01",
        "covered_from": "2026-05-01",
        "covered_until": "2026-05-31",
        "pto_dates": pto_list,
        "holiday_dates": holiday_list,
    }
    member_events: list[dict[str, Any]] = []
    for offset in range(days):
        cur_day = window_start + timedelta(days=offset)
        for p_idx in range(rng.choice([0, 0, 1, 2, 3, 4])):
            ts = datetime.combine(
                cur_day, time(hour=9 + (p_idx * 2), minute=15), tzinfo=UTC
            ).isoformat()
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
    assert tp2["status"] == "complete"
    assert tp3["status"] == "complete"
    assert tp_perm["status"] == "complete"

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
        assert tp2[int_key] == expected_t2[int_key], (
            f"{member.name}.{int_key}: observed={tp2[int_key]!r}, expected={expected_t2[int_key]!r}"
        )
        assert tp_perm[int_key] == tp2[int_key], (
            f"Order/duplicate invariance violated on {member.name}.{int_key}"
        )

    for rate_key in RATE_KEYS:
        _assert_rate_matches(
            tp2[rate_key], expected_t2[rate_key], label=f"{member.name}.{rate_key}", tol=0.01
        )
        assert tp_perm[rate_key] == tp2[rate_key], (
            f"Order/duplicate invariance violated on {member.name}.{rate_key}"
        )

    assert (
        tp2["scheduled_functional_prs"] + tp2["off_schedule_functional_prs"]
        == tp2["functional_prs"]
    )
    assert tp2["qualifying_prs"] <= tp2["functional_prs"]
    assert tp3["qualifying_days"] <= tp2["qualifying_days"]
    assert tp3["qualifying_prs"] <= tp2["qualifying_prs"]
    assert tp3["functional_prs"] == tp2["functional_prs"]
    assert tp3["active_days"] == tp2["active_days"]
    assert tp3["mean_per_active_day"] == tp2["mean_per_active_day"]
    assert tp3["mean_per_scheduled_workday"] == tp2["mean_per_scheduled_workday"]


def test_reference_model_and_metamorphic_relations_across_schedules(tmp_path: Path) -> None:
    """INV-9 (Authority: Normative).

    Cites: task.txt#L3-L5; TESTING.md#T8,T12; validator@cdb8b50a0b02e2c1.
    Checks agreement with independent reference model plus three domain laws across a
    cohort of generated synthetic engineers (including a full-PTO zero-scheduled-day case):
      1. Conservation law: `scheduled_functional_prs + off_schedule_functional_prs == functional_prs`
         and `qualifying_prs <= functional_prs`.
      2. Threshold monotonicity relation: running with `--threshold 3` vs `--threshold 2`
         never increases `qualifying_days` or `qualifying_prs`, while keeping `functional_prs`,
         `active_days`, `mean_per_active_day`, and `mean_per_scheduled_workday` invariant.
      3. Permutation & duplicate-delivery invariance: reversing/shuffling `events` & `coverage`
         and duplicating arbitrary events/receipts yields identical `profile.throughput` values.
    """
    rng = random.Random(20261212)
    ws_a = AscendWorkspace(tmp_path / "run_ordered")
    ws_b = AscendWorkspace(tmp_path / "run_permuted")

    repos = ["acme-synth/service-a", "acme-synth/service-b"]
    window_start = date(2026, 5, 4)  # Monday
    days = 10  # [2026-05-04 .. 2026-05-13]
    as_of_iso = "2026-05-14T15:00:00Z"

    members = [
        SyntheticMember(name=f"Engineer Prop {idx}", github=f"eng-prop-{idx}")
        for idx in range(5)
    ]
    identities: dict[str, list[str]] = {}
    calendars: dict[str, dict[str, Any]] = {}
    events: list[dict[str, Any]] = []

    for idx, member in enumerate(members):
        ws_a.add_member(member)
        ws_b.add_member(member)
        aliases, cal, member_evs = _generate_member_property_schedule(
            rng, idx, member, repos, window_start, days
        )
        identities[member.github] = aliases
        calendars[member.github] = cal
        events.extend(member_evs)

    all_logins = [alias for group in identities.values() for alias in group]
    coverage = _make_full_coverage(
        all_logins,
        repos,
        "2026-05-04T00:00:00Z",
        "2026-05-14T00:00:00Z",
    )

    cfg_payload = {"repositories": repos, "identities": identities, "calendars": calendars}
    cfg_a = ws_a.write_json("cfg.json", cfg_payload)
    src_a = ws_a.write_json("events.json", {"events": events, "coverage": coverage})

    permuted_events = list(events) + rng.sample(events, k=min(10, len(events)))
    rng.shuffle(permuted_events)
    permuted_cov = list(coverage) + list(coverage[:4])
    rng.shuffle(permuted_cov)
    cfg_b = ws_b.write_json("cfg.json", cfg_payload)
    src_b = ws_b.write_json("events.json", {"events": permuted_events, "coverage": permuted_cov})

    common_flags = ["--refresh", "--days", str(days), "--timezone", "UTC", "--as-of", as_of_iso]
    rep_t2 = ws_a.run_report_json(
        [*common_flags, "--threshold", "2", "--throughput-config", str(cfg_a), "--event-source", str(src_a)]
    )
    rep_t3 = ws_a.run_report_json(
        [*common_flags, "--threshold", "3", "--throughput-config", str(cfg_a), "--event-source", str(src_a)]
    )
    rep_perm_t2 = ws_b.run_report_json(
        [*common_flags, "--threshold", "2", "--throughput-config", str(cfg_b), "--event-source", str(src_b)]
    )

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
            _get_throughput(_find_profile(rep_perm_t2, member.name)),
        )

    tp_all_pto = _get_throughput(_find_profile(rep_t2, members[4].name))
    assert tp_all_pto["scheduled_days"] == 0
    assert tp_all_pto["scheduled_functional_prs"] == 0
    assert tp_all_pto["mean_per_scheduled_workday"] is None

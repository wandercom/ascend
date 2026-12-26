"""Work receipts remain descriptive, bounded, isolated by roster alias, and attributed."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import types
import unittest

import pytest

from ascend.analysis.throughput import report_window
from ascend.analysis.work_evidence import read_work_evidence
from ascend.db import init_db

SCOPES = {"github": "exampleorg", "linear": "exampleorg", "slack": "exampleorg"}
LINEAR = {"kind": "linear", "url": "https://linear.app/exampleorg/issue/DEMO-1"}
SLACK = {"kind": "slack", "url": "https://exampleorg.slack.com/archives/C0TEST/p000"}
GITHUB = {"kind": "github", "url": "https://github.com/exampleorg/service/pull/7"}


class WorkEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "receipts.json"
        self.row = {"id": "wf-1", "member": "Person-A", "at": "2026-07-10T14:12:00-05:00",
                    "status": "verified", "summary": "Verified prior provider findings.",
                    "sources": [LINEAR, SLACK]}

    def load(self, *rows, as_of="2026-07-11T10:00:00Z", days=2, timezone="UTC", scopes=SCOPES):
        self.file.write_text(json.dumps({"schema": "ascend-work-evidence/1", "items": rows}))
        _, _, start, end = report_window(days, timezone, as_of)
        return read_work_evidence(self.file, start=start, end=end, scopes=scopes)

    def test_dedup_filter_and_actor_identity(self):
        other = {**self.row, "member": "Person-B"}
        s, out = self.load(self.row, self.row, other)
        self.assertEqual(s, "loaded")
        self.assertEqual({x: len(items) for x, items in out.items()}, {"person-a": 1, "person-b": 1})
        self.assertEqual(out["person-a"][0]["at"], "2026-07-10T19:12:00+00:00")
        self.assertEqual(self.load(self.row, as_of="2026-07-10T18:00:00Z"), ("loaded", {}))
        self.assertEqual(self.load(self.row, as_of="2026-07-15T22:00:00Z"), ("loaded", {}))

    def test_window_is_completed_local_days_like_throughput(self):
        # 23:30 local on July 10 is July 11 UTC: it belongs to a completed local day.
        late = {**self.row, "at": "2026-07-10T23:30:00-05:00"}
        chicago = dict(as_of="2026-07-11T10:00:00-05:00", timezone="America/Chicago")
        self.assertEqual(len(self.load(late, **chicago)[1]["person-a"]), 1)
        # The partial current day is excluded, as throughput excludes it.
        today = {**self.row, "at": "2026-07-11T08:00:00-05:00"}
        self.assertEqual(self.load(today, **chicago), ("loaded", {}))

    def test_missing_is_not_zero_output(self):
        _, _, start, end = report_window(2, "UTC", "2026-07-11T10:00:00Z")
        self.assertEqual(read_work_evidence(self.file, start=start, end=end, scopes=SCOPES),
                         ("unavailable", {}))

    def test_no_default_home_file_is_read(self):
        _, _, start, end = report_window(2, "UTC", "2026-07-11T10:00:00Z")
        self.assertEqual(read_work_evidence(None, start=start, end=end, scopes=SCOPES),
                         ("not_requested", {}))

    def test_unconfigured_scopes_are_disclosed(self):
        self.assertEqual(self.load(self.row, scopes={}), ("unconfigured", {}))
        only_github = {"github": "exampleorg", "linear": "", "slack": ""}
        self.assertEqual(self.load(self.row, scopes=only_github), ("invalid", {}))

    def test_conflicting_receipts_do_not_silently_override(self):
        self.assertEqual(self.load(self.row, {**self.row, "status": "deployed",
                                              "sources": [GITHUB]}), ("invalid", {}))

    def test_cannot_inflate_slack_claim_into_verified_outcome(self):
        brief = {**self.row, "sources": [SLACK]}
        self.assertEqual(self.load(brief), ("invalid", {}))
        self.assertEqual(self.load({**brief, "status": "self_reported"})[0], "loaded")

    def test_merge_and_deploy_need_a_code_host_receipt(self):
        for status in ("merged", "deployed"):
            self.assertEqual(self.load({**self.row, "status": status}), ("invalid", {}))
            self.assertEqual(self.load({**self.row, "status": status, "sources": [LINEAR, GITHUB]})[0],
                             "loaded")

    def test_source_scope_and_status_are_explicit(self):
        for url in ("https://github.com/other/other",
                    "https://github.com/exampleorg-evil/service",
                    "https://github.com/exampleorg/../other/service",
                    "https://github.com/exampleorg/%2e%2e/other",
                    "https://github.com.evil.test/exampleorg/service",
                    "https://github.com:8443/exampleorg/service",
                    "http://github.com/exampleorg/service",
                    "https://github.com/exampleorg"):
            bad = {**self.row, "sources": [{"kind": "github", "url": url}]}
            self.assertEqual(self.load(bad), ("invalid", {}), url)
        self.assertEqual(self.load({**self.row, "status": "completed_assumed"}), ("invalid", {}))


def _analysis(tmp_path, monkeypatch, receipts, **extra):
    from ascend.commands import coach as coach_mod
    import ascend.integrations.github as gh

    conn = init_db(tmp_path / "ascend.db")
    conn.execute("INSERT INTO members (name, title, github, status) "
                 "VALUES ('Person A', 'Product Engineer II', 'person-a', 'active')")
    conn.commit()
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps({"schema": "ascend-work-evidence/1", "items": receipts}))
    monkeypatch.setattr(coach_mod, "_get_conn", lambda: conn)
    monkeypatch.setattr(coach_mod, "load_config", lambda: types.SimpleNamespace(
        repos_dir=str(tmp_path / "none"), github_org="exampleorg",
        linear_workspace="exampleorg", slack_workspace="exampleorg"))
    monkeypatch.setattr(gh, "first_commit_date", lambda *a, **k: "2024-01-01")
    args = types.SimpleNamespace(json=True, copy=False, days=2, sort="name", member=None, team=None,
                                 work_evidence=str(path), timezone="UTC", **extra)
    coach_mod.cmd_report_analysis(args)


def test_offset_less_as_of_is_an_argument_error_not_an_invalid_file(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="--as-of needs a UTC offset"):
        _analysis(tmp_path, monkeypatch, [], as_of="2026-07-11T10:00:00")


def test_receipts_for_handles_outside_the_roster_are_disclosed(tmp_path, monkeypatch, capsys):
    row = {"id": "wf-1", "member": "person-z", "at": "2026-07-10T12:00:00Z", "status": "planned",
           "summary": "Planned work.", "sources": [LINEAR]}
    _analysis(tmp_path, monkeypatch, [row], as_of="2026-07-11T10:00:00Z")
    out = json.loads(capsys.readouterr().out)
    assert out["work_evidence_status"] == "loaded"
    assert out["work_evidence_unmatched_members"] == ["person-z"]
    assert all(p["work_evidence"] == [] for p in out["engineers"])

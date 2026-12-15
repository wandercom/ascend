"""Work receipts remain descriptive, bounded, isolated by roster alias, and attributed."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from ascend.analysis.work_evidence import read_work_evidence


class WorkEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "receipts.json"
        self.row = {"id": "wf-1", "member": "Person-A", "at": "2026-07-10T14:12:00-05:00",
                    "status": "verified", "summary": "Verified prior provider findings.",
                    "sources": [{"kind": "linear", "url": "https://linear.app/exampleorg/issue/DEMO-1"},
                                {"kind": "slack", "url": "https://exampleorg.slack.com/archives/C0TEST/p000"}]}

    def load(self, *rows, as_of="2026-07-11T10:00:00Z", days=2):
        self.file.write_text(json.dumps({"schema": "ascend-work-evidence/1", "items": rows}))
        return read_work_evidence(self.file, days=days, as_of=as_of)

    def test_dedup_filter_and_actor_identity(self):
        other = {**self.row, "member": "Person-B"}
        s, out = self.load(self.row, self.row, other)
        self.assertEqual(s, "loaded")
        self.assertEqual({x: len(items) for x, items in out.items()}, {"person-a": 1, "person-b": 1})
        self.assertEqual(out["person-a"][0]["at"], "2026-07-10T19:12:00+00:00")
        self.assertEqual(self.load(self.row, as_of="2026-07-10T18:00:00Z"), ("loaded", {}))
        self.assertEqual(self.load(self.row, as_of="2026-07-15T22:00:00Z"), ("loaded", {}))

    def test_missing_is_not_zero_output(self):
        self.assertEqual(read_work_evidence(self.file, days=2), ("unavailable", {}))

    def test_conflicting_receipts_do_not_silently_override(self):
        self.assertEqual(self.load(self.row, {**self.row, "status": "deployed"}), ("invalid", {}))

    def test_cannot_inflate_slack_claim_into_verified_outcome(self):
        brief = {**self.row, "sources": [self.row["sources"][1]]}
        self.assertEqual(self.load(brief), ("invalid", {}))
        self.assertEqual(self.load({**brief, "status": "self_reported"})[0], "loaded")

    def test_source_scope_and_status_are_explicit(self):
        bad = {**self.row, "sources": [{"kind": "github", "url": "https://github.com/other/other"}]}
        self.assertEqual(self.load(bad), ("invalid", {}))
        self.assertEqual(self.load({**self.row, "status": "completed_assumed"}), ("invalid", {}))

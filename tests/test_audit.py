import json
import tempfile
import unittest
from pathlib import Path

from dataready.audit import compare_runs, verify_run
from dataready.core import run, sample_config


class RunAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def prepare(self, name, zones, config=None):
        source = self.root / f"{name}.csv"
        rows = ["trip_id,zone,hour,duration,note"]
        rows.extend(f"{i},{zone},8,{duration},ok" for i, (zone, duration) in enumerate(zones))
        source.write_text("\n".join(rows) + "\n", encoding="utf-8")
        result = run(source, config or sample_config("travel"), self.root / "runs")
        return self.root / "runs" / result["run_id"]

    def test_no_drift(self):
        reference = self.prepare("a", [("A", 20), ("B", 30)])
        result = compare_runs(reference, reference)
        self.assertEqual(result["strata"]["total_variation"], 0)
        self.assertEqual(result["strata"]["largest_share_changes"], [])

    def test_known_drift_and_exclusions(self):
        reference = self.prepare("a", [("A", 20), ("A", 30), ("B", 34), ("B", 28)])
        candidate = self.prepare("b", [("A", 20), ("A", 30), ("A", 34), ("C", 28), ("D", 200)])
        result = compare_runs(reference, candidate)
        self.assertEqual(result["strata"]["total_variation"], 0.5)
        self.assertEqual(result["strata"]["new_count"], 1)
        self.assertEqual(result["strata"]["absent_count"], 1)
        self.assertEqual(result["exclusion_rate_delta"], 0.2)
        self.assertEqual(result["issues_per_1000_delta"]["range"], 200)

    def test_empty_clean_pool(self):
        reference = self.prepare("a", [("A", 200)])
        candidate = self.prepare("b", [("B", 10)])
        result = compare_runs(reference, candidate)
        self.assertEqual(result["reference"]["rows_in"], 1)
        self.assertEqual(result["reference"]["rows_clean"], 0)
        self.assertIsNone(result["strata"]["total_variation"])
        self.assertEqual(result["strata"]["new_count"], 1)

    def test_rejects_changed_and_missing_files(self):
        reference = self.prepare("a", [("A", 20)])
        self.assertEqual(len(verify_run(reference)["verified_exports"]), 3)
        (reference / "selected.csv").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            verify_run(reference)
        (reference / "clean.csv").unlink()
        with self.assertRaisesRegex(ValueError, "regular export file"):
            verify_run(reference)

    def test_rejects_changed_identity_and_unexpected_export(self):
        reference = self.prepare("a", [("A", 20)])
        path = reference / "report.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        report["outputs"]["../sample.csv"] = "0" * 64
        path.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Expected exactly"):
            verify_run(reference)
        report["config"]["seed"] = 12
        path.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Run ID"):
            verify_run(reference)

    def test_requires_comparable_profile(self):
        reference = self.prepare("a", [("A", 20)])
        config = sample_config("travel")
        config["strata"] = ["hour"]
        candidate = self.prepare("b", [("B", 10)], config)
        with self.assertRaisesRegex(ValueError, "same fields"):
            compare_runs(reference, candidate)

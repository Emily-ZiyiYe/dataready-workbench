import csv
import json
import random
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dataready import core
from dataready.mix import apportion, select_mix


class MixTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = Path(core.__file__).parent / "samples" / "sensor.csv"
        info = core.run(self.source, core.sample_config("sensor"), self.root)
        self.runpath = self.root / info["run_id"]
        self.out = self.root / "samples"

    def test_integer_quota_invariants(self):
        rng = random.Random(708)
        for _ in range(300):
            counts = {n: rng.randint(1, 80) for n in range(rng.randint(1, 40))}
            for floor in (0, 1):
                budget = rng.randint(floor * len(counts), sum(counts.values()))
                got = apportion(counts, budget, floor)
                self.assertEqual(sum(got.values()), budget)
                self.assertTrue(all(floor <= got[k] <= counts[k] for k in got))

    def test_sensor_rows_and_optimum_per_site(self):
        result = select_mix(self.runpath, 6, 17, self.out)
        with (self.out / result["sample_id"] / "selected.csv").open() as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 6)
        self.assertEqual(len({r["reading_id"] for r in rows}), 6)
        self.assertEqual({r["site"] for r in rows}, {"north", "south", "west"})
        for cell in result["cells"]:
            self.assertLessEqual(abs(cell["selected"] - cell["available"] / 2), 0.5)

    def test_full_budget_byte_matches_parent(self):
        r = select_mix(self.runpath, 12, 27, self.out)
        self.assertEqual(r["selected_sha256"], r["clean_sha256"])

    def test_bad_budget_recovers(self):
        for budget in (0, 2, 13):
            with self.assertRaises(ValueError):
                select_mix(self.runpath, budget, 17, self.out)
        self.assertEqual(len(list(self.out.iterdir())), 0)
        select_mix(self.runpath, 3, 17, self.out)

    def test_concurrent_replay_and_changed_export(self):
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(lambda _: select_mix(self.runpath, 6, 17, self.out), range(6)))
        self.assertTrue(all(r == results[0] for r in results))
        self.assertEqual(len(list(self.out.iterdir())), 1)
        (self.out / results[0]["sample_id"] / "selected.csv").write_text("edited")
        with self.assertRaisesRegex(ValueError, "differs"):
            select_mix(self.runpath, 6, 17, self.out)

    def test_incomplete_cached_report_refused(self):
        path = self.runpath / "report.json"
        report = json.loads(path.read_text())
        report["outputs"] = {}
        path.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "exactly"):
            core.run(self.source, core.sample_config("sensor"), self.root)

    def test_reserved_fields(self):
        config = core.sample_config("sensor")
        config["fields"]["_ROW"] = {"kind": "text"}
        with self.assertRaisesRegex(ValueError, "reserved"):
            core.validate_config(config)

import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import load_fleet
from x96_image import main
from x96_perf import QUALITY, compare_performance

SCENARIO = "1" * 64


def raw(row):
    return json.dumps(row).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


class PerfTests(unittest.TestCase):
    def make_report(self, fleet, *, candidate=False):
        units = {}
        for i, (name, unit) in enumerate(fleet["units"].items(), start=1):
            service = fleet["services"][unit["service"]]
            units[name] = {
                "sid": service["sid"], "input_sha256": f"{i + 3:064x}",
                "boot_login_ms": [990, 1100, 1050] if candidate else [800, 1000, 900],
                "boot_first_part_ms": [2100, 2199, 2200] if candidate else [201, 1000, 2000],
                "latency_ms": ([110] if candidate else [100]) * 19 + [999],
                "cpu_bp": ([5500] if candidate else [5000]) * 19 + [10000],
                "mem_kib": ([900] if candidate else [1000]) + [1200] * 19,
                "cm": [{"copy_sha256": f"{j + 30:064x}", "media_ms": 100000 * j,
                        "detect_ms": (12 if candidate else 10) * j} for j in (1, 2, 3)],
                "quality": dict.fromkeys(QUALITY, 0),
            }
        return {"schema": 1, "release": "new" if candidate else "legacy",
                "scenario_sha256": SCENARIO,
                "build": {"cold_ms": [10, 100, 2000], "warm_ms": [500 if not candidate else 400, 6000, 100],
                          "cache_mixed": False},
                "units": units}

    def setUp(self):
        self.fleet = load_fleet()
        self.old = self.make_report(self.fleet)
        self.new = self.make_report(self.fleet, candidate=True)

    def compare(self, *, candidate_bytes=None, **overrides):
        baseline = raw(self.old)
        candidate = raw(self.new) if candidate_bytes is None else candidate_bytes
        pins = dict(baseline_sha256=sha(baseline), candidate_sha256=sha(candidate), scenario_sha256=SCENARIO)
        return compare_performance(self.fleet, baseline, candidate, **(pins | overrides))

    def test_inclusive_boundaries_are_evaluated_as_integers_or_exact_ratios(self):
        result = self.compare()
        self.assertTrue(result["passed"])
        self.assertFalse(result["deploy_authorized"])
        self.assertEqual(result["build"]["warm_median_ms"], {"baseline": 500, "candidate": 400, "passed": True})
        metrics = result["units"]["unit3"]["metrics"]
        self.assertEqual(metrics["first_part_max_ms"]["candidate"], 2200)
        self.assertEqual(metrics["latency_p95_ms"]["candidate"], 110)  # Upper outlier is not p95.
        self.assertEqual(metrics["cpu_p95_bp"]["candidate"], 5500)
        self.assertEqual(metrics["mem_min_kib"]["candidate"], 900)
        self.assertEqual(metrics["cm_p95_ms_per_hour"]["candidate"], 432)

    def test_each_metric_and_cache_gate_can_fail_independently(self):
        for key, changed, gate in (
                ("boot_login_ms", [100, 200, 1101], "login_max_ms"),
                ("boot_first_part_ms", [100, 120, 2201], "first_part_max_ms"),
                ("latency_ms", [111] * 20, "latency_p95_ms"),
                ("cpu_bp", [5501] * 20, "cpu_p95_bp"),
                ("mem_kib", [899] + [1200] * 19, "mem_min_kib")):
            with self.subTest(key=key):
                self.new = self.make_report(self.fleet, candidate=True)
                self.new["units"]["unit2"][key] = changed
                result = self.compare()
                self.assertFalse(result["passed"])
                self.assertFalse(result["units"]["unit2"]["metrics"][gate]["passed"])
        self.new = self.make_report(self.fleet, candidate=True)
        self.new["units"]["unit1"]["cm"][2]["detect_ms"] += 1
        self.assertFalse(self.compare()["units"]["unit1"]["metrics"]["cm_p95_ms_per_hour"]["passed"])
        self.new = self.make_report(self.fleet, candidate=True)
        for key, after, gate in (("cold_ms", [101] * 3, "cold_median_ms"),
                                 ("warm_ms", [401] * 3, "warm_median_ms"),
                                 ("cache_mixed", True, "cache_isolated")):
            with self.subTest(key=key):
                self.new = self.make_report(self.fleet, candidate=True)
                self.new["build"][key] = after
                self.assertFalse(self.compare()["build"][gate]["passed"])

    def test_no_speed_result_excuses_quality_regression_or_broken_baseline(self):
        for key in QUALITY:
            with self.subTest(key=key):
                unit = self.new["units"]["unit1"]
                unit["quality"][key] = 1
                self.assertFalse(self.compare()["passed"])
                unit["quality"][key] = 0
        self.old["units"]["unit2"]["quality"]["wrong_sid"] = 1
        with self.assertRaisesRegex(ValueError, "baseline must meet"):
            self.compare()

    def test_pins_conditions_and_matched_sample_windows_are_mandatory(self):
        with self.assertRaisesRegex(ValueError, "independent SHA-256"):
            self.compare(candidate_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "benchmark scenario differs"):
            self.compare(scenario_sha256="2" * 64)
        for change, message in (({"input_sha256": "0" * 64}, "input copy"),
                                ({"cpu_bp": [5500] * 21}, "sampling windows"),
                                ({"latency_ms": [110] * 21}, "sample counts differ"),
                                ({"boot_login_ms": [1100] * 2}, "sample count"),
                                ({"sid": True}, "benchmark unit SID")):
            with self.subTest(change=list(change)), self.assertRaisesRegex(ValueError, message):
                self.new = self.make_report(self.fleet, candidate=True)
                self.new["units"]["unit1"].update(change)
                self.compare()
        self.new = self.make_report(self.fleet, candidate=True)
        self.new["units"]["unit1"]["cm"][0]["media_ms"] += 1
        with self.assertRaisesRegex(ValueError, "CM asset set"):
            self.compare()
        with self.assertRaisesRegex(ValueError, "duplicate fields"):
            self.compare(candidate_bytes=b'{"schema":1,"schema":1}')

    def test_zero_mem_available_fails_candidate_and_invalidates_baseline(self):
        self.new["units"]["unit1"]["mem_kib"][0] = 0
        metric = self.compare()["units"]["unit1"]["metrics"]["mem_min_kib"]
        self.assertEqual(metric, {"baseline": 1000, "candidate": 0, "passed": False})
        self.old["units"]["unit1"]["mem_kib"][0] = 0
        with self.assertRaisesRegex(ValueError, "baseline with zero MemAvailable"):
            self.compare()

    def test_missing_unit_and_boolean_metrics_fail_closed(self):
        del self.new["units"]["unit3"]
        with self.assertRaisesRegex(ValueError, "benchmark units"):
            self.compare()
        self.new = self.make_report(self.fleet, candidate=True)
        self.new["units"]["unit2"]["boot_first_part_ms"] = [False, 100, 100]
        with self.assertRaisesRegex(ValueError, "expected integer"):
            self.compare()

    def test_cli_discriminates_failed_threshold_and_invalid_record(self):
        with tempfile.TemporaryDirectory() as temp:
            base, cand = (Path(temp) / name for name in ("old.json", "new.json"))
            self.new["units"]["unit2"]["quality"]["drops"] = 1
            a, b = raw(self.old), raw(self.new)
            base.write_bytes(a)
            cand.write_bytes(b)
            args = ["check-performance", "--baseline", str(base), "--candidate", str(cand),
                    "--baseline-sha256", sha(a), "--scenario-sha256", SCENARIO, "--candidate-sha256"]
            with patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(main([*args, sha(b)]), 3)
                self.assertFalse(json.loads(out.getvalue())["passed"])
            with patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(main([*args, "0" * 64]), 2)


if __name__ == "__main__":
    unittest.main()

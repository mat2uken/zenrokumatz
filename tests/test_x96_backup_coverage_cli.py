"""CLI outcomes for the offline backup interval comparison."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import load_fleet


class BackupCoverageCLI(unittest.TestCase):
    def test_report_has_distinct_success_gap_and_invalid_outcomes(self):
        fleet = load_fleet()
        service = fleet["services"][fleet["units"]["unit3"]["service"]]
        identity = {key: service[key] for key in ("sid", "network_id", "channel")}

        def part(start, end, label):
            return dict(start_ms=start, end_ms=end, **identity,
                        copy_sha256=hashlib.sha256(label.encode()).hexdigest())

        start, end = 1_800_000_000_000, 1_800_000_010_000
        report = dict(schema=1, unit="unit3",
                      primary=dict(recorder="unit3", parts=[part(start - 10, start, "before"),
                                                            part(end, end + 10, "after")]),
                      alternate=dict(recorder="fixture-source", parts=[part(start - 10, end + 10, "substitute")]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"

            def run(pin=None):
                raw = json.dumps(report).encode()
                path.write_bytes(raw)
                return subprocess.run([sys.executable, "-B", str(ROOT / "tools/x96_image.py"),
                                       "check-backup-coverage", "--unit", "unit3", "--report", str(path),
                                       "--report-sha256", pin if pin is not None else hashlib.sha256(raw).hexdigest(),
                                       "--window-start-ms", str(start), "--window-end-ms", str(end),
                                       "--overlap-ms", "10", "--alternate-recorder", "fixture-source"],
                                      check=False, capture_output=True, text=True, timeout=15)

            good = run()
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertTrue(json.loads(good.stdout)["coverage_passed"])
            report["alternate"]["parts"][0]["end_ms"] -= 1
            gap = run()
            self.assertEqual(gap.returncode, 3, gap.stderr)
            self.assertFalse(json.loads(gap.stdout)["alternate_continuous"])
            bad = run(pin="0" * 64)
            self.assertEqual(bad.returncode, 2)
            self.assertIn("SHA-256 mismatch", bad.stderr)
            self.assertFalse(bad.stdout)


if __name__ == "__main__":
    unittest.main()

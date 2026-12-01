"""Synthetic same-service backup reports; no live recorder or media input."""
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_backup_coverage import check_backup_coverage
from x96_fleet import load_fleet

UNIT = "unit1"
ALTERNATE = "independent-recorder-1"
START = 1_800_000_000_000
END = START + 1_000
OVERLAP = 100
BEFORE = START - OVERLAP
AFTER = END + OVERLAP
MAX_MS = 253_402_300_799_999
MAX_REPORT_BYTES = 1 << 20


class BackupCoverageTests(unittest.TestCase):
    def setUp(self):
        self.fleet = load_fleet()
        self.service = self.fleet["services"][self.fleet["units"][UNIT]["service"]]
        self.report = {
            "schema": 1,
            "unit": UNIT,
            "primary": {"recorder": UNIT, "parts": [
                self.part(BEFORE, BEFORE + 50, 1),
                self.part(BEFORE + 50, START, 2),
                self.part(END, END + 50, 3),
                self.part(END + 50, AFTER, 4),
            ]},
            "alternate": {"recorder": ALTERNATE, "parts": [
                self.part(BEFORE, START, 5),
                self.part(START, END, 6),
                self.part(END, AFTER, 7),
            ]},
        }

    def part(self, start, end, copy_id):
        return {
            "start_ms": start, "end_ms": end,
            **{key: self.service[key] for key in ("sid", "network_id", "channel")},
            "copy_sha256": hashlib.sha256(f"fixture-copy-{copy_id}".encode()).hexdigest(),
        }

    def raw(self):
        return json.dumps(self.report, separators=(",", ":")).encode("utf-8")

    def check(self, *, raw=None, unit=UNIT, **overrides):
        if raw is None:
            raw = self.raw()
        arguments = {
            "report_sha256": hashlib.sha256(raw).hexdigest(),
            "window_start_ms": START, "window_end_ms": END,
            "overlap_ms": OVERLAP, "alternate_recorder": ALTERNATE,
        }
        return check_backup_coverage(self.fleet, unit, raw, **(arguments | overrides))

    def assert_coverage(self, verdict, *, alternate=True, before=True, after=True):
        for key, expected in (
            ("coverage_passed", alternate and before and after),
            ("alternate_continuous", alternate),
            ("primary_before_overlap", before),
            ("primary_after_overlap", after),
            ("write_authorized", False),
            ("boot_authorized", False),
            ("promote_authorized", False),
        ):
            self.assertIs(verdict[key], expected, key)

    def test_half_open_touching_parts_cover_window_without_live_io(self):
        with (patch("builtins.open", side_effect=AssertionError("unexpected file read")),
              patch("io.open", side_effect=AssertionError("unexpected file read")),
              patch("socket.socket", side_effect=AssertionError("unexpected socket")),
              patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess"))):
            self.assert_coverage(self.check())

    def test_single_ms_gap_in_each_required_interval_fails_only_its_gate(self):
        cases = (
            ("alternate", 0, "start_ms", 1, {"alternate": False}),
            ("alternate", 1, "start_ms", 1, {"alternate": False}),
            ("alternate", 2, "end_ms", -1, {"alternate": False}),
            ("primary", 0, "start_ms", 1, {"before": False}),
            ("primary", 1, "start_ms", 1, {"before": False}),
            ("primary", 1, "end_ms", -1, {"before": False}),
            ("primary", 2, "start_ms", 1, {"after": False}),
            ("primary", 3, "start_ms", 1, {"after": False}),
            ("primary", 3, "end_ms", -1, {"after": False}),
        )
        for source, index, key, delta, flags in cases:
            part = self.report[source]["parts"][index]
            with self.subTest(source=source, index=index, key=key), patch.dict(part, {key: part[key] + delta}):
                self.assert_coverage(self.check(), **flags)

    def test_coverage_clips_outer_gaps_and_ignores_primary_maintenance_gap(self):
        for i, source in enumerate(("primary", "alternate")):
            parts = self.report[source]["parts"]
            parts[0]["start_ms"] -= 10
            parts[-1]["end_ms"] += 10
            parts.insert(0, self.part(BEFORE - 30, BEFORE - 11, 10 + i))
            parts.append(self.part(AFTER + 11, AFTER + 30, 12 + i))
        self.assert_coverage(self.check())

    def test_alternate_cannot_borrow_primary_overlap_even_with_full_primary_window(self):
        self.report["primary"]["parts"] = [self.part(BEFORE, AFTER, 20)]
        self.report["alternate"]["parts"] = [self.part(START, END, 21)]
        self.assert_coverage(self.check(), alternate=False)

    def test_report_pin_binds_exact_bytes(self):
        raw = self.raw()
        with self.assertRaises(ValueError):
            self.check(raw=raw + b" ", report_sha256=hashlib.sha256(raw).hexdigest())
        for pin in (None, 1, "g" * 64, "0" * 63, "0" * 64):
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                self.check(report_sha256=pin)

    def test_recorder_ids_must_match_independent_expected_ids(self):
        primary = self.report["primary"]
        alternate = self.report["alternate"]
        with patch.dict(primary, recorder=ALTERNATE), self.assertRaises(ValueError):
            self.check()
        with patch.dict(alternate, recorder="unrelated-recorder"), self.assertRaises(ValueError):
            self.check()
        for unit, registered in self.fleet["units"].items():
            for recorder in (unit, registered["hostname"]):
                with (
                    self.subTest(recorder=recorder),
                    patch.dict(alternate, recorder=recorder),
                    self.assertRaises(ValueError),
                ):
                    self.check(alternate_recorder=recorder)
        for invalid in (None, True, "", "-recorder", "Recorder", "recorder_1", "recorderé", "a" * 49):
            with self.subTest(recorder=invalid), patch.dict(alternate, recorder=invalid), self.assertRaises(ValueError):
                self.check(alternate_recorder=invalid)
        with patch.dict(alternate, recorder="0" + "a" * 47):
            self.assert_coverage(self.check(alternate_recorder=alternate["recorder"]))
        with patch.dict(self.report, unit="unit2"), self.assertRaises(ValueError):
            self.check()
        with self.assertRaises(ValueError):
            self.check(unit="unit999")

    def test_copy_hash_collision_is_malformed_at_touch_and_across_recorders(self):
        primary = self.report["primary"]["parts"]
        alternate = self.report["alternate"]["parts"]
        for same_hash, destination in (
            (primary[0], primary[1]),
            (alternate[0], alternate[1]),
            (primary[3], alternate[2]),
        ):
            with (
                self.subTest(boundary=destination["start_ms"]),
                patch.dict(destination, copy_sha256=same_hash["copy_sha256"]),
                self.assertRaises(ValueError),
            ):
                self.check()
        outside = self.part(AFTER + 1, AFTER + 2, 7)
        primary.append(outside)
        with self.assertRaises(ValueError):
            self.check()

    def test_all_parts_must_match_typed_service_identity_even_outside_window(self):
        primary = self.report["primary"]["parts"]
        alternate = self.report["alternate"]["parts"]
        primary.append(self.part(AFTER + 1, AFTER + 2, 30))
        for part in (primary[-1], alternate[0]):
            for key, bad in (
                ("sid", part["sid"] + 1), ("sid", float(part["sid"])),
                ("network_id", part["network_id"] + 1), ("network_id", float(part["network_id"])),
                ("channel", part["channel"] + " "), ("channel", True), ("copy_sha256", "?"),
            ):
                with self.subTest(key=key, bad=bad), patch.dict(part, {key: bad}), self.assertRaises(ValueError):
                    self.check()

    def test_overlaps_and_reversed_parts_are_errors_not_coverage_gaps(self):
        for source in ("primary", "alternate"):
            row = self.report[source]
            parts = row["parts"]
            with (
                self.subTest(source=source, defect="1ms overlap"),
                patch.dict(parts[1], start_ms=parts[1]["start_ms"] - 1),
                self.assertRaises(ValueError),
            ):
                self.check()
            with (
                self.subTest(source=source, defect="swapped"),
                patch.dict(row, parts=[parts[1], parts[0], *parts[2:]]),
                self.assertRaises(ValueError),
            ):
                self.check()
            for end in (parts[0]["start_ms"], parts[0]["start_ms"] - 1):
                with self.subTest(source=source, end=end), patch.dict(parts[0], end_ms=end), self.assertRaises(ValueError):
                    self.check()

    def test_timestamps_and_overlap_are_strict_and_bounded(self):
        part = self.report["alternate"]["parts"][-1]
        for key in ("start_ms", "end_ms"):
            for invalid in (0, -1, True, float(part[key]), str(part[key]), MAX_MS + 1):
                with self.subTest(key=key, invalid=invalid), patch.dict(part, {key: invalid}), self.assertRaises(ValueError):
                    self.check()
        for key, bad in (
            ("window_start_ms", True), ("window_start_ms", str(START)),
            ("window_start_ms", OVERLAP),  # Derived left edge would be the excluded epoch 0.
            ("window_end_ms", float(END)), ("window_end_ms", START),
            ("window_end_ms", MAX_MS - OVERLAP + 1),  # Derived right edge exceeds year 9999.
            ("window_end_ms", MAX_MS + 1), ("overlap_ms", 0),
            ("overlap_ms", 100.0), ("overlap_ms", True), ("overlap_ms", 3_600_001),
        ):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                self.check(**{key: bad})

    def test_year_9999_and_one_hour_inclusive_limits(self):
        overlap = 3_600_000
        end = MAX_MS - overlap
        start = end - 1
        self.report["primary"]["parts"] = [self.part(start - overlap, start, 30), self.part(end, MAX_MS, 31)]
        self.report["alternate"]["parts"] = [self.part(start - overlap, MAX_MS, 32)]
        self.assert_coverage(self.check(window_start_ms=start, window_end_ms=end, overlap_ms=overlap))

    def test_exact_schema_and_duplicate_json_keys(self):
        primary = self.report["primary"]
        part = primary["parts"][0]
        for row, required in ((self.report, "unit"), (primary, "recorder"), (part, "copy_sha256")):
            with self.subTest(required=required, defect="extra"), patch.dict(row, extra=0), self.assertRaises(ValueError):
                self.check()
            with self.subTest(required=required, defect="missing"), patch.dict(row), self.assertRaises(ValueError):
                del row[required]
                self.check()
        for schema in (True, 1.0, "1", 2):
            with self.subTest(schema=schema), patch.dict(self.report, schema=schema), self.assertRaises(ValueError):
                self.check()
        duplicate = self.raw().replace(b'"schema":1', b'"schema":1,"schema":1', 1)
        nested_duplicate = self.raw().replace(b'"recorder":"unit1"', b'"recorder":"unit1","recorder":"unit1"', 1)
        for raw in (duplicate, nested_duplicate, b"null", b"{", b"\xff"):
            with self.subTest(raw=raw[:32]), self.assertRaises(ValueError):
                self.check(raw=raw)

    def test_report_size_and_part_count_caps(self):
        at_cap = self.raw().ljust(MAX_REPORT_BYTES, b" ")
        self.assert_coverage(self.check(raw=at_cap))
        with self.assertRaises(ValueError):
            self.check(raw=at_cap + b" ")
        for i, source in enumerate(("primary", "alternate")):
            row = self.report[source]
            for bad in ([], {}, None):
                with self.subTest(source=source, parts=bad), patch.dict(row, parts=bad), self.assertRaises(ValueError):
                    self.check()
            missing = 512 - len(row["parts"])
            row["parts"].extend(self.part(AFTER + j, AFTER + j + 1, 100 + 512 * i + j) for j in range(missing))
        self.assert_coverage(self.check())
        for source in ("primary", "alternate"):
            row = self.report[source]
            extra = row["parts"] + [self.part(AFTER + 512, AFTER + 513, 1200)]
            with self.subTest(source=source), patch.dict(row, parts=extra), self.assertRaises(ValueError):
                self.check()


if __name__ == "__main__":
    unittest.main()

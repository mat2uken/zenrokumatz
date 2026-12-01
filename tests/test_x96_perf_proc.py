from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from x96_perf_proc import MAX_MEMINFO_BYTES, MAX_STAT_BYTES, proc_sample


BEFORE = (100, 20, 30, 200, 40, 5, 5, 0)
AFTER = (120, 25, 40, 250, 50, 8, 6, 1)
MEMINFO = b"MemTotal:  2048000 kB\nMemAvailable:\t1536000 kB\nMemFree:       123 kB\n"
UINT64_MAX = (1 << 64) - 1


def _cpu(counters):
    return ("cpu  " + " ".join(map(str, counters)) + "\n").encode("ascii")


class ProcSampleTests(unittest.TestCase):
    def test_uses_only_aggregate_cpu_and_mem_available(self):
        result = proc_sample(
            _cpu(BEFORE) + b"cpu0 unrelated text\nintr 12 0 3\n",
            b"cpu0 54 90 12 0 0 0 0 0\n" + _cpu(AFTER).rstrip(b"\n"),
            MEMINFO + b"MemAvailableFuture: unrelated",
        )
        self.assertEqual(result, {"cpu_bp": 4000, "mem_kib": 1536000})
        self.assertTrue(all(type(value) is int for value in result.values()))

    def test_idle_and_iowait_are_unused_and_rounding_is_half_up(self):
        for used, idle, iowait, expected in (
            (0, 1, 1, 0), (4, 0, 0, 10000), (1, 29, 2, 313),
            (1, 30, 2, 303), (1, 4, 1, 1667),
        ):
            after = (used, 0, 0, idle, iowait, 0, 0, 0)
            with self.subTest(after=after):
                self.assertEqual(proc_sample(_cpu((0,) * 8), _cpu(after), MEMINFO)["cpu_bp"], expected)

    def test_accepts_uint64_counters_without_overflow_in_total_or_rounding(self):
        after = (UINT64_MAX, UINT64_MAX, 0, UINT64_MAX, UINT64_MAX, 0, 0, 0)
        result = proc_sample(_cpu((0,) * 8), _cpu(after), b"MemAvailable: 1 kB")
        self.assertEqual(result, {"cpu_bp": 5000, "mem_kib": 1})

    def test_zero_mem_available_is_valid_low_memory_observation(self):
        result = proc_sample(_cpu((0,) * 8), _cpu((1,) * 8), b"MemAvailable: 0 kB\n")
        self.assertEqual(result["mem_kib"], 0)

    def test_guest_columns_do_not_double_count_user_or_nice(self):
        for first, last in (((8,), (16,)), ((8, 3), (16, 5))):
            with self.subTest(columns=len(first)):
                result = proc_sample(_cpu(BEFORE + first), _cpu(AFTER + last), MEMINFO)
                self.assertEqual(result["cpu_bp"], 4000)

    def test_missing_duplicate_and_malformed_stat_rows_fail(self):
        for supplied in (
            b"cpu0 0 0 0 0 0 0 0 0\n", b"cpu\n", _cpu(AFTER) * 2,
            _cpu(AFTER) + b"\tcpu malformed\n", _cpu(AFTER[:-1]),
            _cpu(AFTER + (0, 0, 0)),
        ):
            with self.subTest(supplied=supplied), self.assertRaises(ValueError):
                proc_sample(_cpu(BEFORE), supplied, MEMINFO)

    def test_stat_counters_are_unsigned_decimal_not_raw_error_data(self):
        for bad in (-1, "+1", "1_0", "secret-fixture-data", UINT64_MAX + 1, "0" * 21):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                ValueError, r"^stat cpu: (invalid unsigned decimal|unsigned decimal out of range)$",
            ):
                proc_sample(_cpu((bad,) + BEFORE[1:]), _cpu(AFTER), MEMINFO)

    def test_any_backward_counter_fails_even_if_the_total_rose(self):
        for field in range(8):
            after = list(AFTER)
            after[field] = BEFORE[field] - 1 if BEFORE[field] else 0
            before = list(BEFORE)
            before[field] = after[field] + 1
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "went backward"):
                proc_sample(_cpu(before), _cpu(after), MEMINFO)
        before_wrap = (UINT64_MAX,) + BEFORE[1:]
        with self.assertRaisesRegex(ValueError, "went backward"):
            proc_sample(_cpu(before_wrap), _cpu(AFTER), MEMINFO)

    def test_no_time_elapsed_fails_even_if_only_guest_increased(self):
        with self.assertRaisesRegex(ValueError, "no CPU time"):
            proc_sample(_cpu(BEFORE), _cpu(BEFORE), MEMINFO)
        with self.assertRaisesRegex(ValueError, "no CPU time"):
            proc_sample(_cpu(BEFORE + (1,)), _cpu(BEFORE + (2,)), MEMINFO)

    def test_guest_counters_require_same_layout_and_sane_values(self):
        for first, last in (
            ((), (0,)), ((0, 0), (0,)),
            ((BEFORE[0] + 1,), (AFTER[0],)), ((0, 0), (0, AFTER[1] + 1)),
            ((2, 1), (1, 2)), ((1, 2), (2, 1)),
            ((0,), ("-1",)), ((0, 0), (0, UINT64_MAX + 1)),
        ):
            with self.subTest(first=first, last=last), self.assertRaises(ValueError):
                proc_sample(_cpu(BEFORE + first), _cpu(AFTER + last), MEMINFO)

    def test_mem_available_is_required_unique_positive_and_explicitly_kb(self):
        for supplied in (
            b"MemFree: 999 kB\n", MEMINFO + b"MemAvailable: 1 kB\n",
            MEMINFO + b"MemAvailable 1 kB\n",
            b"MemAvailable: -1 kB\n", b"MemAvailable: +1 kB\n",
            b"MemAvailable: 1\n", b"MemAvailable: 1 KiB\n",
            b"MemAvailable: 1 kB extra\n", b"MemAvailable: 18446744073709551616 kB\n",
        ):
            with self.subTest(supplied=supplied), self.assertRaises(ValueError):
                proc_sample(_cpu(BEFORE), _cpu(AFTER), supplied)

    def test_rejects_non_bytes_empty_non_ascii_and_raw_controls(self):
        args = (_cpu(BEFORE), _cpu(AFTER), MEMINFO)
        for slot, good in enumerate(args):
            for supplied in (good.decode("ascii"), b"", bytearray(good),
                             *(good + bad for bad in (b"\xff", b"\x00", b"\r", b"\x7f", b"\v"))):
                with self.subTest(slot=slot, supplied=supplied), self.assertRaises(ValueError):
                    proc_sample(*args[:slot], supplied, *args[slot + 1:])

    def test_snapshot_size_caps_apply_to_each_input_including_unrelated_lines(self):
        args = (_cpu(BEFORE), _cpu(AFTER), MEMINFO)
        for slot, cap in enumerate((MAX_STAT_BYTES, MAX_STAT_BYTES, MAX_MEMINFO_BYTES)):
            with self.subTest(slot=slot):
                padded = args[slot].ljust(cap, b"x")
                self.assertEqual(proc_sample(*args[:slot], padded, *args[slot + 1:])["cpu_bp"], 4000)
                with self.assertRaisesRegex(ValueError, "bounded"):
                    proc_sample(*args[:slot], padded + b"x", *args[slot + 1:])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/python3
"""Isolated native SI/EIT and logo regressions; synthetic TS only, no devices.

The C fixture includes the production EIT main/dispatch and controls only its
clock. Build outputs, state and logos live in a unique temporary directory.
"""
import json
import os
from pathlib import Path
import select
import shlex
import struct
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
LOGO = ROOT / "package/pix-tuner/logo"
EIT = ROOT / "package/stb-streamer/src"


def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xFFFFFFFF
    return crc


def finish(data, flags=0xB000):
    data = bytearray(data)
    size = len(data) + 4 - 3
    data[1:3] = struct.pack(">H", flags | size)
    return bytes(data) + struct.pack(">I", crc32_mpeg(data))


def pat(sid, *, ts_id=1, pmt_pid=0x100, preceding=()):
    rows = b"".join(struct.pack(">HH", service, 0xE000 | pid)
                    for service, pid in (*preceding, (sid, pmt_pid)))
    return finish(b"\x00\x00\x00" + struct.pack(">H", ts_id) + b"\xc1\x00\x00" + rows)


def rewrite_section(raw, offset, value, flags=0xB000):
    data = bytearray(raw[:-4])
    data[offset:offset + len(value)] = value
    return finish(data, flags=flags)


def eit(sid=35864, following=False, padding=0):
    data = bytearray.fromhex("4e00000000c100017dc37dc3014e")
    data[3:5] = struct.pack(">H", sid)
    data[6] = int(following)
    event = 1601 if following else 1599
    when = bytes.fromhex("efb2112400000600" if following else "efb2090000022400")
    # Real ARIB text: LS1 then NOW, which decodes to fullwidth ＮＯＷ.
    desc = bytes.fromhex("4d096a706e040e4e4f5700")
    while padding:
        n = min(padding, 200)
        desc += bytes([0xFE, n]) + bytes(n)
        padding -= n
    data += struct.pack(">H", event) + when + struct.pack(">H", len(desc)) + desc
    return finish(data)


def start_bytes(start_ms):
    """EIT start time: MJD(16bit) + BCD hh mm ss, in JST."""
    local = start_ms + 9 * 3600 * 1000
    days, rem = divmod(local, 86400000)
    hh, rem = divmod(rem, 3600000)
    mm, rem = divmod(rem, 60000)
    return struct.pack(">H", days + 40587) + bytes(
        int("%02d" % v, 16) for v in (hh, mm, rem // 1000))


def duration_bytes(duration_ms):
    """EIT duration: 3-byte BCD hh mm ss."""
    seconds = duration_ms // 1000
    hh, rem = divmod(seconds, 3600)
    mm, ss = divmod(rem, 60)
    return bytes(int("%02d" % v, 16) for v in (hh, mm, ss))


def name_desc(text):
    """short_event_descriptor with the LS1 single-byte shift, like eit() above."""
    body = b"\x0e" + text.encode("ascii")
    content = b"jpn" + bytes([len(body)]) + body
    return bytes([0x4D, len(content)]) + content


def schedule_eit(sid=35864, table=0x50, sec_num=0, last_sec=1, events=()):
    """EIT schedule section: [(event_id, start_ms, duration_ms, name|None), ...]"""
    data = bytearray([table, 0, 0])  # table_id + section_length placeholder
    data += struct.pack(">H", sid)
    data += bytes([0xC1, sec_num, last_sec])
    data += bytes.fromhex("7dc37dc3")  # same tsid/onid as the present/following fixtures
    data += bytes([last_sec, table])
    for event_id, start_ms, duration_ms, text in events:
        desc = name_desc(text) if text else b""
        data += struct.pack(">H", event_id) + start_bytes(start_ms) + duration_bytes(duration_ms)
        data += struct.pack(">H", len(desc)) + desc
    return finish(bytes(data))


def packet(pid, data, pusi=False, cc=0):
    assert len(data) <= 184
    return bytes([0x47, (pid >> 8) | (0x40 if pusi else 0), pid & 255,
                  0x10 | (cc & 15)]) + data + b"\xff" * (184 - len(data))


def section(pid, data):
    result = packet(pid, b"\x00" + data[:183], pusi=True)
    data = data[183:]
    cc = 1
    while data:
        result += packet(pid, data[:184], cc=cc)
        data = data[184:]
        cc += 1
    return result


class EitSectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="eit-sections-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.base = Path(cls.tmp.name)
        cls.cc = shlex.split(os.environ.get("CC", "cc"))
        cls.common = ["-std=c11", "-O1", "-Wall", "-Wextra",
                      "-Wno-unused-parameter", "-D_POSIX_C_SOURCE=200809L",
                      "-I" + str(LOGO), "-I" + str(EIT)]
        cls.deps = [str(LOGO / name) for name in
                    ("logo_cdt.c", "logo_store.c", "ts_section.c")]
        cls.deps += [str(EIT / "arib_text.c")]
        cls.fixture = cls.base / "test_eit_sections"
        cls.native = cls.base / "eit_watch"
        cls.inspect_native = cls.base / "eit_watch-inspect-guarded"
        guarded = cls.base / "inspect_guarded.c"
        # Any attempt to enter live I/O/clock code must fail, even if it would
        # have consulted an absent default file or written outside the test cwd.
        guarded.write_text("\n".join([
            "#define _GNU_SOURCE",
            "#include <stdio.h>",
            "#include <stdlib.h>",
            "#include <time.h>",
            '#include "logo_store.h"',
            "#define fopen(...) (exit(91), (FILE *)0)",
            "#define rename(...) (exit(91), -1)",
            "#define clock_gettime(...) (exit(91), -1)",
            "#define time(...) (exit(91), (time_t)-1)",
            "#define logo_store_mkdirs(...) (exit(91), -1)",
            "#define logo_store_write(...) (exit(91), -1)",
            "#include " + json.dumps(str(EIT / "eit_watch.c")),
            "",
        ]))
        cls.logo = cls.base / "test_dt295_logo"
        cls.logo_cli = cls.base / "pix-dt295-logo"
        for source, output, deps in (
            (ROOT / "tests/test_eit_sections.c", cls.fixture, cls.deps),
            (EIT / "eit_watch.c", cls.native, cls.deps),
            (guarded, cls.inspect_native, cls.deps),
            (ROOT / "tests/test_dt295_logo.c", cls.logo,
             cls.deps + [str(LOGO / "logo_carousel.c")]),
            (LOGO / "pix_dt295_logo.c", cls.logo_cli,
             cls.deps + [str(LOGO / "logo_carousel.c")]),
        ):
            result = subprocess.run(cls.cc + cls.common + [str(source)] + deps
                                    + ["-o", str(output)], capture_output=True, text=True)
            if result.returncode:
                raise AssertionError(result.stdout + result.stderr)

    def setUp(self):
        self.run_tmp = tempfile.TemporaryDirectory(dir=self.base, prefix="case-")
        self.addCleanup(self.run_tmp.cleanup)
        self.case = Path(self.run_tmp.name)
        self.state = self.case / "program.txt"
        self.epg = self.case / "epg.json"

    def stream(self, data, logos=False, native=False):
        cmd = [str(self.native if native else self.fixture), "--state", str(self.state)]
        if logos:
            cmd += ["--logo-dir", str(self.case / "logos")]
        if native:
            # The schedule cache only writes through the production main's own
            # --epg argument; fixtures disable it in the C fixture above.
            cmd += ["--epg", str(self.epg)]
        result = subprocess.run(cmd, input=data, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout, data, "TS pass-through changed bytes")
        return result

    def epg_events(self):
        """Parses the schedule file the production main wrote."""
        self.assertTrue(self.epg.exists(), "epg.json was not written")
        return json.loads(self.epg.read_text())

    def test_callback_synthetic_cases(self):
        result = subprocess.run([str(self.fixture), "--fixtures", str(self.state)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test_eit_sections: ok", result.stdout)

    def test_cold_present_tail_before_following_and_stdout_identity(self):
        current, future = eit(padding=210), eit(following=True)
        tail = current[183:]
        data = section(0, pat(35864))
        data += packet(0x12, b"\x00" + current[:183], pusi=True)
        data += packet(0x12, bytes([len(tail)]) + tail + future, pusi=True, cc=1)
        # Exercise multiple main read batches while the logo tap is enabled.
        data += packet(0x1FFF, b"\xff" * 184) * 300
        self.assertFalse(self.state.exists())
        self.stream(data, logos=True)
        state = dict(line.split("=", 1) for line in self.state.read_text().splitlines())
        # continues/stops let the streamer keep one segment for this
        # programme even when the station reports another starting event.
        self.assertEqual(state, dict(service="35864", event="1599", start="1794960000000",
                                     duration="8640000", wall="1794967250000",
                                     continues="1", stops="0", name="ＮＯＷ"))

    def test_back_to_back_wrong_service_then_current(self):
        data = section(0, pat(35864))
        data += packet(0x12, b"\x00" + eit(35865) + eit(), pusi=True)
        self.stream(data)
        self.assertIn("name=ＮＯＷ\n", self.state.read_text())

    def test_following_and_wrong_pid_do_not_seed_cold_state(self):
        data = section(0, pat(35864)) + section(0x12, eit(following=True))
        data += section(0x27, eit()) + section(0x12, eit(35865))
        self.stream(data)
        self.assertFalse(self.state.exists())

    def test_crc_invalid_section_rejected_and_recovered(self):
        bad = bytearray(eit())
        bad[-1] ^= 1
        prefix = section(0, pat(35864)) + section(0x12, bytes(bad))
        self.stream(prefix)
        self.assertFalse(self.state.exists())
        self.stream(prefix + section(0x12, eit()))
        self.assertIn("name=ＮＯＷ\n", self.state.read_text())

    def test_bs_pointer_zero_mult_packet_current_still_selected(self):
        self.stream(section(0, pat(211)) + section(0x12, eit(211, padding=700))
                    + section(0x12, eit(211, following=True)))
        state = self.state.read_text()
        self.assertIn("service=211\n", state)
        self.assertIn("event=1599\n", state)
        self.assertIn("name=ＮＯＷ\n", state)

    def test_native_production_main_pass_through(self):
        self.stream(section(0, pat(35864)) + section(0x12, eit())
                    + packet(0x1FFF, b"\xff" * 184) * 300, native=True)

    # ---- offline inspection: no state/EPG/logo files, clock or TS output ----

    INSPECT_AT = 1794967250000
    INSPECT_SID = 35864
    INSPECT_TS_ID = 0x7dc3
    INSPECT_PMT = 0x131
    INSPECT_ERROR = b"eit_watch: service inspection failed\n"

    def inspect_run(self, data, *, sid=INSPECT_SID, at=INSPECT_AT, args=None, guarded=True):
        if args is None:
            args = ["--inspect-service", str(sid), "--at-ms", str(at)]
        exe = self.inspect_native if guarded else self.native
        result = subprocess.run([str(exe), *args], input=data, capture_output=True,
                                timeout=10, cwd=self.case)
        self.assertEqual(list(self.case.iterdir()), [], "offline inspection created a file")
        return result

    def inspect_rejected(self, data, **kwargs):
        result = self.inspect_run(data, **kwargs)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr, self.INSPECT_ERROR)
        self.assertEqual(result.stdout, b"")

    def inspect_ok(self, data, *, event_id=1599, network_id=INSPECT_TS_ID, **kwargs):
        result = self.inspect_run(data, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertLess(len(result.stdout), 128)
        pairs = json.loads(result.stdout, object_pairs_hook=list)
        self.assertEqual(len(pairs), 5, "expected exactly five unique JSON fields")
        self.assertEqual(dict(pairs), dict(service_id=self.INSPECT_SID, pmt_pid=self.INSPECT_PMT,
                                          network_id=network_id, ts_id=self.INSPECT_TS_ID,
                                          event_id=event_id))
        self.assertTrue(all(type(value) is int for _, value in pairs))

    def inspect_pat(self, **kwargs):
        options = dict(ts_id=self.INSPECT_TS_ID, pmt_pid=self.INSPECT_PMT)
        options.update(kwargs)
        return pat(self.INSPECT_SID, **options)

    def test_inspect_exact_target_after_1seg(self):
        one_seg = 0x8d98
        table = self.inspect_pat(preceding=((0, 0x10), (one_seg, 0x100)))
        data = section(0, table) + packet(0x12, b"\x00" + eit(one_seg) + eit(), pusi=True)
        self.inspect_ok(data, guarded=False)
        self.inspect_ok(data)

    def test_inspect_requires_pat_before_matching_eit(self):
        correct_pat, correct_eit = section(0, self.inspect_pat()), section(0x12, eit())
        for data in (b"", correct_pat, correct_eit, correct_eit + correct_pat,
                     section(0, pat(35865, ts_id=self.INSPECT_TS_ID)) + correct_eit,
                     correct_pat + section(0x12, eit(35865)),
                     correct_pat + section(0x12, rewrite_section(eit(), 8, b"\x00\x01")),
                     correct_pat + section(0x27, eit())):
            with self.subTest(data=data[:20]):
                self.inspect_rejected(data)
        self.inspect_ok(correct_eit + correct_pat + correct_eit)

    def test_inspect_rejects_bad_pat_or_eit_and_wrong_time(self):
        pat_data, eit_data = self.inspect_pat(), eit()
        for broken in (pat_data[:-1] + bytes([pat_data[-1] ^ 1]),
                       rewrite_section(pat_data, 5, b"\xc0"),
                       rewrite_section(pat_data, 5, b"\xc1", flags=0x3000),
                       finish(pat_data[:-4] + b"\x00"),
                       self.inspect_pat(pmt_pid=0x1fff)):
            self.inspect_rejected(section(0, broken) + section(0x12, eit_data))
        prefix = section(0, pat_data)
        for broken in (eit_data[:-1] + bytes([eit_data[-1] ^ 1]),
                       rewrite_section(eit_data, 5, b"\xc0"),
                       rewrite_section(eit_data, 5, b"\xc1", flags=0x3000),
                       rewrite_section(eit_data, 0, b"\x4f"),  # other TS present/following
                       rewrite_section(eit_data, 0, b"\x60"),  # other TS schedule
                       rewrite_section(eit_data, 18, b"\x0a"),  # invalid BCD, numeric hour 10
                       rewrite_section(eit_data, 24, b"\x0f\xff"),  # oversized descriptor loop
                       rewrite_section(eit_data, 27, b"\xff"),  # oversized TLV
                       finish(eit_data[:-4] + b"\x00")):  # torn second event in valid CRC
            with self.subTest(section=broken[:24]):
                self.inspect_rejected(prefix + section(0x12, broken))
        data = prefix + section(0x12, eit_data)
        self.inspect_rejected(data, at=1794959999999)
        self.inspect_ok(data, at=1794960000000)
        self.inspect_rejected(data, at=1794968640000)
        self.inspect_rejected(prefix + section(0x12, eit(following=True)))

    def test_inspect_accepts_actual_schedule_and_disregards_names(self):
        event = (1599, 1794960000000, 8640000, "PRIVATE TITLE")
        scheduled = schedule_eit(table=0x5f, events=[event])
        prefix = section(0, self.inspect_pat())
        # Give ONID a distinct value so it cannot accidentally come from the PAT.
        with_onid = rewrite_section(scheduled, 10, b"\x01\x23", flags=0xF000)
        self.inspect_ok(prefix + section(0x12, with_onid), network_id=0x123)
        self.inspect_ok(prefix + section(0x12, eit()) + section(0x12, scheduled))

    def test_inspect_accepts_distinct_pat_sections_of_same_version(self):
        other = pat(35865, ts_id=self.INSPECT_TS_ID)
        first = rewrite_section(other, 6, b"\x00\x01")
        second = rewrite_section(self.inspect_pat(), 6, b"\x01\x01")
        matching = section(0, second) + section(0x12, eit())
        self.inspect_rejected(matching)  # the PAT declares a section we did not see
        self.inspect_ok(section(0, first) + matching + section(0, first))
        self.inspect_ok(matching + section(0, first))

    def test_inspect_retains_single_snapshot_duplicate_row_behavior(self):
        table = self.inspect_pat(preceding=((self.INSPECT_SID, self.INSPECT_PMT),))
        self.inspect_ok(section(0, table) + section(0x12, eit()))

    def test_inspect_rejects_conflicting_valid_evidence(self):
        p, e = section(0, self.inspect_pat()), section(0x12, eit())
        different_id = rewrite_section(eit(), 14, b"\x01\x23")
        different_onid = rewrite_section(eit(), 10, b"\x01\x23")
        different_duration = rewrite_section(eit(), 22, b"\x30")
        withdrawn = finish(eit()[:14])  # well-formed empty section
        other = pat(35865, ts_id=self.INSPECT_TS_ID)
        for data in (p + e + section(0, self.inspect_pat(pmt_pid=0x132)),
                     p + e + section(0, self.inspect_pat(ts_id=1)),
                     p + e + section(0, other),
                     p + e + section(0, rewrite_section(other, 5, b"\xc3")),
                     p + e + section(0x12, different_id),
                     p + e + section(0x12, different_onid),
                     p + e + section(0x12, different_duration),
                     p + e + section(0x12, withdrawn),
                     p + e + section(0x12, rewrite_section(withdrawn, 5, b"\xc3")),
                     section(0, self.inspect_pat(preceding=((self.INSPECT_SID, 0x132),))) + e):
            self.inspect_rejected(data)

    def test_inspect_rejects_malformed_current_pat_after_matching_event(self):
        raw_pat = self.inspect_pat()
        prefix = section(0, raw_pat) + section(0x12, eit())
        invalid_row = self.inspect_pat(pmt_pid=0x1fff)
        malformed = (
            rewrite_section(invalid_row, 5, b"\xc3"),  # New version, reserved PMT PID.
            rewrite_section(raw_pat, 5, b"\xc3", flags=0x3000),  # False short syntax.
            rewrite_section(raw_pat, 5, b"\xc3\x01\x00"),  # Invalid numbering.
            finish(raw_pat[:5]),  # CRC-correct but no current/next field.
        )
        for bad in malformed:
            with self.subTest(bad=bad.hex()):
                self.inspect_rejected(prefix + packet(0, b"\x00" + bad, pusi=True, cc=1))
        # A corrupt packet or a future PAT must not invalidate current evidence.
        corrupt = malformed[0][:-1] + bytes([malformed[0][-1] ^ 1])
        corrupt_short = malformed[1][:-1] + bytes([malformed[1][-1] ^ 1])
        future = rewrite_section(invalid_row, 5, b"\xc2")
        for ignored in (corrupt, corrupt_short, future):
            with self.subTest(ignored=ignored.hex()):
                self.inspect_ok(prefix + packet(0, b"\x00" + ignored, pusi=True, cc=1))

    def test_inspect_validates_transport_framing_before_emitting_result(self):
        p = section(0, self.inspect_pat())
        long_eit = section(0x12, eit(padding=210))
        self.inspect_ok(p + long_eit)
        bad_cc = bytearray(long_eit)
        bad_cc[188 + 3] ^= 1
        self.inspect_rejected(p + bytes(bad_cc))
        other = eit(35865, padding=210)
        first = packet(0x12, b"\x00" + other[:183], pusi=True)
        tail = other[183:]
        self.inspect_rejected(p + first + packet(0x12, tail + eit(), cc=1))
        self.inspect_ok(p + first + packet(0x12, bytes([len(tail)]) + tail + eit(),
                                           pusi=True, cc=1))
        data = p + long_eit
        for trailing in (b"\xff", bytes(188),
                         b"\x47\x1f\xff\x00" + bytes(184),
                         b"\x47\x1f\xff\x30\xff" + bytes(183),
                         packet(0x12, b"\xff", pusi=True)):
            self.inspect_rejected(data + trailing)

    def test_inspect_bounds_input_even_after_matching_event(self):
        data = section(0, self.inspect_pat()) + section(0x12, eit())
        null_packet = packet(0x1fff, b"")
        count = ((32 * 1024 * 1024) - len(data)) // len(null_packet)
        at_limit = data + null_packet * count
        self.inspect_ok(at_limit)
        self.inspect_rejected(at_limit + null_packet)

    def test_inspect_requires_exact_cli_and_redacts_bad_arguments(self):
        sid, at = str(self.INSPECT_SID), str(self.INSPECT_AT)
        args = ["--inspect-service", sid, "--at-ms", at]
        for invalid in (args[2:] + args[:2], args[:-1], args + ["secret.ts"],
                        args + ["--state", str(self.state)],
                        ["--logo-dir", str(self.case / "logos"), *args],
                        [args[0], "0", *args[2:]], [args[0], "65536", *args[2:]],
                        [args[0], "0x8c18", *args[2:]], [args[0], "+" + sid, *args[2:]],
                        args[:-1] + ["not-a-time"], args[:-1] + ["9223372036854775808"]):
            self.inspect_rejected(b"", args=invalid)

    # ---- opt-in live service selection (production main, fixed clock) ----

    def live_run(self, data, *, sid=INSPECT_SID, options=None, status=0):
        paths = ["--state", str(self.state), "--epg", str(self.epg)]
        if options is None:
            options = [] if sid is None else ["--service-id", str(sid)]
        result = subprocess.run([str(self.fixture), *paths, *options], input=data,
                                capture_output=True, timeout=10, cwd=self.case)
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(result.stdout, data if status != 2 else b"")
        return result.stderr.decode()

    def assert_no_metadata(self):
        self.assertFalse(self.state.exists(), "stale program state remains")
        self.assertFalse(self.epg.exists(), "stale EPG remains")

    def test_live_selects_target_after_1seg_and_preserves_ts(self):
        one_seg = 0x8d98
        table = self.inspect_pat(preceding=((0, 0x10), (one_seg, 0x100)))
        data = section(0, table) + packet(0x12, b"\x00" + eit(one_seg) + eit(), pusi=True)
        data += packet(0x1fff, b"") * 300  # Multiple main read batches.
        # Legacy intentionally restores the previous file, so run it cold.
        for explicit, expected in ((None, one_seg), (self.INSPECT_SID, self.INSPECT_SID)):
            with self.subTest(explicit=explicit):
                self.live_run(data, sid=explicit)
                self.assertIn(f"service={expected}\n", self.state.read_text())
                self.assertEqual(self.epg_events()["serviceId"], expected)

    def test_live_requires_complete_current_pat_before_eit_start(self):
        p = section(0, self.inspect_pat())
        e = section(0x12, eit())
        other = pat(35865, ts_id=self.INSPECT_TS_ID)
        first = section(0, rewrite_section(self.inspect_pat(), 6, b"\x00\x01"))
        last = section(0, rewrite_section(other, 6, b"\x01\x01"))
        long_eit = section(0x12, eit(padding=210))
        broken_crc = self.inspect_pat()[:-1] + bytes([self.inspect_pat()[-1] ^ 1])
        for data in (e + p, section(0, other) + e, first + e + last,
                     first + long_eit[:188] + last + long_eit[188:],
                     last + last + e, section(0, broken_crc) + e,
                     section(0, rewrite_section(self.inspect_pat(), 5, b"\xc0")) + e,
                     section(0, rewrite_section(self.inspect_pat(), 6, b"\x01\x00")) + e,
                     section(0, self.inspect_pat(pmt_pid=0x1fff)) + e,
                     section(0, self.inspect_pat(preceding=((self.INSPECT_SID, self.INSPECT_PMT),))) + e,
                     first + section(0, rewrite_section(self.inspect_pat(), 6, b"\x01\x01")) + e):
            with self.subTest(data=data[:22]):
                self.live_run(data)
                self.assert_no_metadata()
        self.live_run(first + e + last + e)
        self.assertIn("event=1599\n", self.state.read_text())

    def test_live_ignores_wrong_tsid_and_noncurrent_eit(self):
        p = section(0, self.inspect_pat())
        for bad in (rewrite_section(eit(), 8, b"\x00\x01"),
                    rewrite_section(eit(), 5, b"\xc0"), eit(35865)):
            self.live_run(p + section(0x12, bad))
            self.assert_no_metadata()
        self.live_run(p + section(0x12, eit()))
        self.assertIn("event=1599\n", self.state.read_text())

    def test_live_repetition_retains_metadata_and_version_change_resets_it(self):
        raw_pat = self.inspect_pat()
        p, e = section(0, raw_pat), section(0x12, eit())
        future = (1700, self.INSPECT_AT + 3600000, 1800000, "OLD")
        prefix = p + e + section(0x12, schedule_eit(events=[future]))
        # Ensure epg.json has been flushed before the next PAT, not just cached.
        prefix += packet(0x1fff, b"") * 128
        nameless = section(0x12, schedule_eit(events=[(1599, 1794960000000, 8640000, None)]))
        updated = section(0, rewrite_section(raw_pat, 5, b"\xc3"))
        partial_update = section(0, rewrite_section(raw_pat, 5, b"\xc3\x00\x01"))

        self.live_run(prefix + p + nameless)
        self.assertIn("name=ＮＯＷ\n", self.state.read_text())
        self.assertEqual([ev["eventId"] for ev in self.epg_events()["events"]], [1599, 1700])
        for suffix in (partial_update + e, updated,
                       section(0x12, eit(padding=210))[:188] + updated +
                       section(0x12, eit(padding=210))[188:]):
            self.live_run(prefix + suffix)
            self.assert_no_metadata()
        self.live_run(prefix + updated + nameless)
        self.assertTrue(self.state.read_text().endswith("name=\n"))
        [event] = self.epg_events()["events"]
        self.assertEqual((event["eventId"], event["name"]), (1599, ""))

    def test_live_clears_on_loss_or_conflict_and_does_not_follow_new_identity(self):
        p, e = section(0, self.inspect_pat()), section(0x12, eit())
        other = pat(35865, ts_id=self.INSPECT_TS_ID)
        loss = section(0, rewrite_section(other, 5, b"\xc3"))
        conflict = section(0, other)  # Same-version repeat no longer has target.
        other_ts = section(0, self.inspect_pat(ts_id=1))
        other_ts_eit = section(0x12, rewrite_section(eit(), 8, b"\x00\x01"))
        other_pmt = section(0, rewrite_section(self.inspect_pat(pmt_pid=0x132), 5, b"\xc3"))
        prefix = p + e + packet(0x1fff, b"") * 128
        for suffix in (loss + e, conflict + p + e, other_ts + other_ts_eit + e, other_pmt + e):
            with self.subTest(suffix=suffix[:22]):
                self.live_run(prefix + suffix)
                self.assert_no_metadata()
        recovered = section(0, rewrite_section(self.inspect_pat(), 5, b"\xc5"))
        self.live_run(p + e + loss + recovered + e)
        self.assertIn("event=1599\n", self.state.read_text())
        self.assertEqual(self.epg_events()["serviceId"], self.INSPECT_SID)

    def test_live_current_malformed_pat_revokes_existing_metadata(self):
        original = self.inspect_pat()
        p, e = section(0, original), section(0x12, eit())
        prefix = p + e + packet(0x1fff, b"") * 128
        malformed = (
            self.inspect_pat(pmt_pid=0x1fff),  # Structurally invalid row.
            rewrite_section(original, 6, b"\x01\x00"),  # Invalid section numbering.
            rewrite_section(original, 5, b"\xc1", flags=0x3000),  # False short syntax.
            finish(original[:-4] + b"\x00"),  # Partial programme row.
            rewrite_section(self.inspect_pat(pmt_pid=0x1fff), 5, b"\xc3"),
        )
        for bad in malformed:
            with self.subTest(bad=bad.hex()):
                self.live_run(prefix + section(0, bad) + e + p + e)
                self.assert_no_metadata()
        future_bad = rewrite_section(self.inspect_pat(pmt_pid=0x1fff), 5, b"\xc2")
        self.live_run(prefix + section(0, future_bad))
        self.assertIn("event=1599\n", self.state.read_text())
        self.assertEqual(self.epg_events()["serviceId"], self.INSPECT_SID)

    def test_live_tracks_forward_pat_versions_without_reactivating_old_pat(self):
        original = self.inspect_pat()
        p, e = section(0, original), section(0x12, eit())
        def version(v):
            return section(0, rewrite_section(original, 5, bytes([0xc1 | (v << 1)])))

        other = pat(35865, ts_id=self.INSPECT_TS_ID)
        loss = section(0, rewrite_section(other, 5, b"\xc3"))
        for transition in (loss + p, version(16) + p):
            self.live_run(p + e + transition + e)
            self.assert_no_metadata()
        # Serial order accepts a forward skip under half the range and 31 -> 0.
        for old, new in ((0, 4), (31, 0)):
            transition = version(old) + e + version(new)
            self.live_run(transition)
            self.assert_no_metadata()
            self.live_run(transition + e + version(old) + version(new))
            self.assertIn("event=1599\n", self.state.read_text())
            self.assertEqual(self.epg_events()["serviceId"], self.INSPECT_SID)

    def test_live_rejects_crc_correct_malformed_eit_before_cache_mutation(self):
        p = section(0, self.inspect_pat())
        good = eit()
        malformed = (rewrite_section(good, 24, b"\x0f\xff"),
                     rewrite_section(good, 27, b"\xff"),
                     rewrite_section(good, 12, b"\x02"),
                     rewrite_section(good, 18, b"\x0a"),
                     finish(good[:-4] + b"\x00"))
        for bad in malformed:
            with self.subTest(bad=bad.hex()):
                self.live_run(p + section(0x12, bad))
                self.assert_no_metadata()
        # The legacy parser tolerates the bad descriptor-loop length.
        self.live_run(p + section(0x12, malformed[0]), sid=None)
        self.assertIn("event=1599\n", self.state.read_text())

    def test_live_never_restores_old_program_or_epg(self):
        def seed():
            self.state.write_text("service=35864\nevent=1599\nstart=1794960000000\n"
                                  "duration=8640000\nname=OLD\n")
            self.epg.write_text('{"serviceId":35864,"events":[{"eventId":1598}]}')

        seed()
        log = self.live_run(b"", sid=None)
        self.assertIn("(previous=OLD)", log)
        self.assertTrue(self.state.exists())
        self.assertTrue(self.epg.exists())
        log = self.live_run(b"")
        self.assertIn("(previous=-)", log)
        self.assert_no_metadata()
        seed()
        current = schedule_eit(events=[(1599, 1794960000000, 8640000, None)])
        self.live_run(section(0, self.inspect_pat()) + section(0x12, current))
        self.assertTrue(self.state.read_text().endswith("name=\n"))
        self.assertEqual([ev["eventId"] for ev in self.epg_events()["events"]], [1599])

    def test_live_reports_output_failures_without_dropping_ts(self):
        data = section(0, self.inspect_pat()) + section(0x12, eit())
        self.state.mkdir()  # Deterministically makes unlink fail, even as root.
        self.epg.write_text("OLD")
        log = self.live_run(data, status=1)
        self.assertIn(f"cannot remove stale metadata at {self.state}:", log)
        self.assertTrue(self.state.is_dir())
        self.assertFalse(self.epg.exists())

        self.state.rmdir()
        tmp = self.state.with_suffix(".txt.tmp")
        tmp.mkdir()
        log = self.live_run(data, status=1)
        self.assertIn(f"cannot open {tmp}:", log)
        self.assert_no_metadata()

        tmp.rmdir()
        epg_tmp = self.epg.with_suffix(".json.tmp")
        epg_tmp.mkdir()
        log = self.live_run(data, status=1)
        self.assertIn("event=1599", log)  # The state was published before the EPG flush failed.
        self.assertIn(f"cannot open {epg_tmp}:", log)
        self.assert_no_metadata()

    def test_live_output_update_failure_revokes_both_published_files(self):
        cmd = [str(self.fixture), "--state", str(self.state), "--epg", str(self.epg),
               "--service-id", str(self.INSPECT_SID)]
        p, e = section(0, self.inspect_pat()), section(0x12, eit())
        tmp = self.state.with_suffix(".txt.tmp")
        changed = section(0x12, rewrite_section(eit(), 14, b"\x01\x23"))
        barrier = packet(0x1fff, b"")

        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=self.case) as proc:
            try:
                for chunk in (p + e, barrier):
                    # Reading this second batch guarantees metadata from the first
                    # batch was flushed before the output failure is introduced.
                    proc.stdin.write(chunk)
                    proc.stdin.flush()
                    forwarded = b""
                    while len(forwarded) < len(chunk):
                        self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                        got = os.read(proc.stdout.fileno(), len(chunk) - len(forwarded))
                        self.assertTrue(got, "watcher stopped before forwarding TS")
                        forwarded += got
                    self.assertEqual(forwarded, chunk)
                self.assertIn("event=1599\n", self.state.read_text())
                self.assertEqual(self.epg_events()["serviceId"], self.INSPECT_SID)
                tmp.mkdir()
                data = changed + p + e
                output, stderr = proc.communicate(data, timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertEqual(output, data)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(f"cannot open {tmp}:", stderr.decode())
        self.assertNotIn("event=291", stderr.decode(), "failed publication logged as normal")
        self.assert_no_metadata()

    def test_live_rejects_output_path_collisions_before_invalidating(self):
        state_tmp = self.state.with_suffix(".txt.tmp")
        self.state.write_text("previous state")
        state_tmp.write_text("previous tmp")
        for state, epg in ((self.state, self.state), (self.state, state_tmp), (state_tmp, self.state)):
            with self.subTest(state=state, epg=epg):
                log = self.live_run(b"", options=["--state", str(state), "--epg", str(epg),
                                    "--service-id", str(self.INSPECT_SID)], status=2)
                self.assertIn("requires distinct state and EPG outputs and .tmp paths", log)
                self.assertEqual(self.state.read_text(), "previous state")
                self.assertEqual(state_tmp.read_text(), "previous tmp")

    def test_live_rejects_unframed_target_eit_and_continuity_splice(self):
        p = section(0, self.inspect_pat())
        other = eit(35865, padding=210)
        first = packet(0x12, b"\x00" + other[:183], pusi=True)
        tail = other[183:]
        bad_frame = first + packet(0x12, tail + eit(), cc=1)
        bad_cc = bytearray(section(0x12, eit(padding=210)))
        bad_cc[188 + 3] ^= 1
        for bad in (bad_frame, bytes(bad_cc)):
            with self.subTest(bad=bad[:8].hex()):
                self.live_run(p + bad)
                self.assert_no_metadata()
        framed = first + packet(0x12, bytes([len(tail)]) + tail + eit(), pusi=True, cc=1)
        self.live_run(p + framed)
        self.assertIn("service=35864\n", self.state.read_text())

    def test_live_decimal_cli_leaves_legacy_and_offline_diagnostics_unchanged(self):
        for args in (["--service-id"], *(["--service-id", value] for value in
                     ("", "0", "65536", "0x8c18", "+1", "-1", " 1", "1 ", "１２", "9" * 30)),
                     ["--service-id", "1", "--service-id", "2"]):
            with self.subTest(args=args):
                log = self.live_run(b"", options=args, status=2)
                self.assertIn("--service-id requires one decimal SID", log)
        self.assert_no_metadata()
        for sid in (1, 65535):
            data = section(0, pat(sid, ts_id=self.INSPECT_TS_ID)) + section(0x12, eit(sid))
            self.live_run(data, sid=sid)
            self.assertIn(f"service={sid}\n", self.state.read_text())
        log = self.live_run(b"", options=["--unsupported"], status=2)
        self.assertEqual(log, f"usage: {self.fixture} [--state PATH] [--epg PATH] "
                              "[--logo-dir DIR] [--logo-debug]\n")
        log = self.live_run(b"", options=["--service-id", "1", "--at-ms", "1"], status=1)
        self.assertEqual(log.encode(), self.INSPECT_ERROR)

    # ---- schedule cache (/v1/epg に供給する epg.json) ----

    def test_schedule_events_cached_and_short_items_filtered(self):
        now_ms = int(time.time() * 1000) // 1000 * 1000  # EIT 開始時刻は秒分解能
        long_event = (5001, now_ms + 6 * 3600 * 1000, 3600000, "FUTURE")
        short_event = (5002, now_ms + 7 * 3600 * 1000, 120000, "PROMO")
        data = section(0, pat(35864))
        data += section(0x12, schedule_eit(events=[long_event, short_event]))
        self.assertFalse(self.epg.exists())
        self.stream(data, native=True)
        body = self.epg_events()
        self.assertEqual(body["serviceId"], 35864)
        self.assertLess(abs(body["generatedAt"] - now_ms), 60000)
        self.assertEqual(len(body["events"]), 1, "3分未満の番宣を番組として扱わない")
        event = body["events"][0]
        self.assertEqual(event, dict(eventId=5001, startAt=now_ms + 6 * 3600 * 1000,
                                     duration=3600000, name="ＦＵＴＵＲＥ"))

    def test_past_events_pruned_and_output_sorted(self):
        now_ms = int(time.time() * 1000) // 1000 * 1000  # EIT 開始時刻は秒分解能
        stale = (5100, now_ms - 30 * 3600 * 1000, 1800000, "OLD")
        future = (5101, now_ms + 6 * 3600 * 1000, 1800000, "NEW")
        data = section(0, pat(35864))
        data += section(0x12, schedule_eit(events=[future, stale]))
        self.stream(data, native=True)
        body = self.epg_events()
        self.assertEqual([e["eventId"] for e in body["events"]], [5101],
                         "24時間より昔に終わった番組を捨てる")

    def test_schedule_name_arrives_after_first_section(self):
        now_ms = int(time.time() * 1000) // 1000 * 1000  # EIT 開始時刻は秒分解能
        data = section(0, pat(35864))
        data += section(0x12, schedule_eit(events=[(5200, now_ms + 6 * 3600 * 1000, 1800000, None)]))
        data += section(0x12, schedule_eit(table=0x51, sec_num=1,
                                           events=[(5200, now_ms + 6 * 3600 * 1000, 1800000, "NAMED")]))
        self.stream(data, native=True)
        event = self.epg_events()["events"][0]
        self.assertEqual(event["name"], "ＮＡＭＥＤ")

    def test_schedule_wrong_service_and_crc_rejected(self):
        now_ms = int(time.time() * 1000) // 1000 * 1000  # EIT 開始時刻は秒分解能
        data = section(0, pat(35864))
        data += section(0x12, schedule_eit(sid=35865, events=[(5300, now_ms + 6 * 3600 * 1000, 1800000, "X")]))
        bad = bytearray(schedule_eit(events=[(5301, now_ms + 6 * 3600 * 1000, 1800000, "Y")]))
        bad[-1] ^= 1
        data += section(0x12, bytes(bad))
        self.stream(data, native=True)
        self.assertFalse(self.epg.exists(), "他局とCRC不正のセクションは採らない")

    def test_shared_logo_collector_regressions(self):
        sample, dummy = self.case / "logo.ts", self.case / "dummy.ts"
        result = subprocess.run([str(self.logo), str(sample), str(dummy)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test_dt295_logo: ok", result.stdout)
        out = self.case / "logo-out"
        result = subprocess.run([str(self.logo_cli), "--out", str(out), "--wait", "5",
                                 "--system", "bs", "--tsid", "0x40f1"],
                                input=sample.read_bytes(), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        for name in ("400211.png", "400212.png", "index.json"):
            self.assertGreater((out / name).stat().st_size, 0)
        self.assertIn('"id": 400211', (out / "index.json").read_text())
        empty = self.case / "logo-dummy-out"
        result = subprocess.run([str(self.logo_cli), "--out", str(empty), "--wait", "5",
                                 "--quiet"], input=dummy.read_bytes(),
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 3, result.stderr.decode())
        self.assertEqual(list(empty.glob("*.png")), [])


if __name__ == "__main__":
    unittest.main()

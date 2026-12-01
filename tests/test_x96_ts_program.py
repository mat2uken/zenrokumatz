from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import load_fleet
from x96_ts_program import select_ts_program


UNIT_SIDS = {"unit1": 35864, "unit2": 211, "unit3": 35856}


def main(sid=35856):
    return {
        "program_id": sid, "pmt_pid": 4097, "pcr_pid": 258,
        "streams": [
            {"index": 0, "id": "0x102", "codec_type": "video", "codec_name": "mpeg2video",
             "width": 1920, "height": 1080, "side_data_list": [{}]},
            {"index": 1, "id": "0x103", "codec_type": "audio", "codec_name": "aac", "channels": 2},
        ],
    }


def one_seg():
    return {
        "program_id": 36720, "pmt_pid": 4096, "pcr_pid": 256,
        "streams": [
            {"index": 2, "id": "0x100", "codec_type": "video", "codec_name": "h264",
             "width": 320, "height": 180},
            {"index": 3, "id": "0x101", "codec_type": "audio", "codec_name": "aac", "channels": 1},
        ],
    }


def encode(*programs):
    return json.dumps({"programs": programs}, indent=4).encode("utf-8") + b"\n"


class TsProgram(unittest.TestCase):
    def setUp(self):
        self.fleet = load_fleet()

    def select(self, *programs, unit="unit3"):
        return select_ts_program(self.fleet, unit, encode(*programs))

    def test_matches_exact_fleet_sid_in_either_order_for_all_units(self):
        before = deepcopy(self.fleet)
        for unit, sid in UNIT_SIDS.items():
            first, second = main(sid), one_seg()
            for programs in ((first, second), (second, first)):
                with self.subTest(unit=unit, first_sid=programs[0]["program_id"]):
                    result = self.select(*programs, unit=unit)
                    scope = result.pop("scope")
                    self.assertIn("offline", scope)
                    self.assertIn("not source or provenance proof or launch authorization", scope)
                    self.assertEqual(result, {
                        "unit": unit, "sid": sid, "pmt_pid": 4097, "pcr_pid": 258,
                        "video_pid": 258, "audio_pid": 259, "video_codec": "mpeg2video",
                        "width": 1920, "height": 1080, "audio_codec": "aac", "channels": 2,
                    })
        self.assertEqual(self.fleet, before)

    def test_rejects_absent_sid_without_falling_back_to_hd_or_one_seg(self):
        for programs in ((), (one_seg(),), (main(35864), one_seg())):
            with self.subTest(program_count=len(programs)), self.assertRaisesRegex(ValueError, "target SID absent"):
                self.select(*programs)
        with self.assertRaisesRegex(ValueError, "unregistered unit"):
            self.select(main(), unit="unit4")
        self.fleet["services"]["sbs"]["sid"] = "35856"
        with self.assertRaisesRegex(ValueError, "sbs.sid"):
            self.select(main())

    def test_normalized_shape_with_allowed_ancillary_streams_and_dedicated_pcr(self):
        for codec in ("h264", "hevc"):
            program = main()
            program["pcr_pid"] = 0x1FFE
            program["nb_streams"] = 4
            program["streams"][0].update(codec_name=codec, width=1280, height=720)
            program["streams"][1]["channels"] = 1
            program["streams"].extend((
                {"index": 5, "id": "0x20", "codec_type": "data"},
                {"index": 6, "id": "0x189", "codec_type": "subtitle", "codec_name": "arib_caption"},
            ))
            with self.subTest(codec=codec):
                result = self.select(program, one_seg())
                self.assertEqual((result["video_codec"], result["pcr_pid"], result["channels"]), (codec, 0x1FFE, 1))
                self.assertEqual((result["video_pid"], result["audio_pid"]), (0x102, 0x103))

    def test_no_pcr_sentinel_is_valid_only_for_unrelated_programs(self):
        data_service = {
            "program_id": 65535, "pmt_pid": 4098, "pcr_pid": 0x1FFF,
            "streams": [{"index": 4, "id": "0x190", "codec_type": "data"}],
        }
        self.assertEqual(self.select(data_service, main())["pcr_pid"], 0x102)
        program = main()
        program["pcr_pid"] = 0x1FFF
        with self.assertRaisesRegex(ValueError, "pcr_pid"):
            self.select(data_service, program)

    def test_rejects_target_one_seg_unknown_types_and_ambiguous_av(self):
        low = one_seg()
        low["program_id"] = UNIT_SIDS["unit3"]
        with self.assertRaisesRegex(ValueError, "width"):
            self.select(low, main(211))
        for i in (0, 1):
            program = main()
            unneeded = deepcopy(program["streams"][i])
            unneeded.update(index=8, id="0x200", codec_name="unknown")
            program["streams"].append(unneeded)
            with self.subTest(extra=unneeded["codec_type"]), self.assertRaisesRegex(ValueError, "exactly one"):
                self.select(program)
            program["streams"].pop()
            del program["streams"][i]
            with self.subTest(missing=i), self.assertRaisesRegex(ValueError, "exactly one"):
                self.select(program)
        program = main()
        program["streams"].append({"index": 9, "id": "0x200", "codec_type": "attachment"})
        with self.assertRaisesRegex(ValueError, "codec_type"):
            self.select(program)

    def test_rejects_noncanonical_program_identity_and_pids(self):
        cases = {
            "program_id": (True, "35856", 35856.0, 0, 65536, None),
            "pmt_pid": (True, "0x1001", "4097", 4097.0, 0, 31, 8191, 8192, -1, None),
            "pcr_pid": (False, "258", 258.0, 0, 31, 8191, 8192, -1, None),
            "streams": ({}, None),
        }
        for key, values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    program = main()
                    if value is None:
                        del program[key]
                    else:
                        program[key] = value
                    self.select(program)
        for key, values in {
            "index": (False, 0.0, "0", -1, None),
            "id": (258, "258", "0X102", "0xABC", "0x0102", "0x102\n", "0x１２３",
                   "0x0", "0x12", "0x1f", "0x1fff", "0x2000", "0x10000", None),
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, rf"stream\.{key}"):
                    sibling = one_seg()
                    if value is None:
                        del sibling["streams"][0][key]
                    else:
                        sibling["streams"][0][key] = value
                    self.select(main(), sibling)

    def test_rejects_invalid_av_properties_even_with_hd_alternative(self):
        for stream, key, values, error in (
            (0, "width", (1279, True, "1920", 1920.0, None), "width"),
            (0, "height", (719, True, "1080", 1080.0, None), "height"),
            (0, "codec_name", ("mpeg1video", "H264", None), "video"),
            (1, "codec_name", ("aac_latm", "mp2", None), "AAC"),
            (1, "channels", (0, -1, True, "2", 2.0, None), "channels"),
        ):
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, error):
                    program = main()
                    if value is None:
                        del program["streams"][stream][key]
                    else:
                        program["streams"][stream][key] = value
                    hd_sibling = one_seg()
                    hd_sibling["streams"][0].update(width=1920, height=1080)
                    self.select(hd_sibling, program)

    def test_rejects_duplicate_program_id_and_pmt_pid_even_outside_target(self):
        for key in ("program_id", "pmt_pid"):
            third = {"program_id": 65535, "pmt_pid": 4098, "pcr_pid": 300, "streams": []}
            second = one_seg()
            third[key] = second[key]
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"duplicate {key}"):
                self.select(second, main(), third)

    def test_rejects_duplicates_and_collisions_within_target(self):
        for key, expected in (("id", "duplicate elementary PID"), ("index", "duplicate stream index")):
            program = main()
            program["streams"][1][key] = program["streams"][0][key]
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, expected):
                self.select(program)
        for pid in (258, 259):
            program = main()
            program["pmt_pid"] = pid
            with self.subTest(pid=pid), self.assertRaisesRegex(ValueError, "PMT PID conflicts"):
                self.select(program)

    def test_rejects_any_target_pids_shared_across_programs(self):
        program = main()
        program["pcr_pid"] = 0x150
        program["streams"].append({"index": 7, "id": "0x301", "codec_type": "data"})
        for pid in (0x1001, 0x150, 0x102, 0x103, 0x301):
            other = one_seg()
            other["streams"][1]["id"] = hex(pid)
            with self.subTest(pid=pid), self.assertRaisesRegex(ValueError, "PID shared"):
                self.select(other, program)
        for key in ("pmt_pid", "pcr_pid"):
            other = one_seg()
            other[key] = 0x103
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "PID shared"):
                self.select(program, other)

    def test_strict_bounded_utf8_json_and_document_shape(self):
        raw = encode(main())
        limit = 128 * 1024
        largest = raw + b" " * (limit - len(raw))
        self.assertEqual(select_ts_program(self.fleet, "unit3", largest)["sid"], 35856)
        for bad in (b"", largest + b" ", raw.decode(), bytearray(raw)):
            with self.subTest(input_type=type(bad)), self.assertRaisesRegex(ValueError, "128 KiB"):
                select_ts_program(self.fleet, "unit3", bad)
        for bad in (b"\xff", b"\xef\xbb\xbf" + raw, raw[:-2], raw + b"{}",
                    raw.replace(b"[\n", b"[NaN,\n", 1),
                    raw.replace(b"{}", b'{"ignored":1e999}')):
            with self.subTest(prefix=bad[:20]), self.assertRaisesRegex(ValueError, "malformed UTF-8 JSON") as cm:
                select_ts_program(self.fleet, "unit3", bad)
            self.assertIsNone(cm.exception.__context__)
        # A decoder may accept this depth; the root schema still rejects the array.
        with self.assertRaises(ValueError):
            select_ts_program(self.fleet, "unit3", b"[" * 5000 + b"0" + b"]" * 5000)
        for bad in (b"[]", b"{}", b'{"programs":{}}', b'{"programs":[],"streams":[]}'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "top-level programs"):
                select_ts_program(self.fleet, "unit3", bad)
        with self.assertRaisesRegex(ValueError, "program: expected object"):
            self.select(None)
        program = main()
        program["streams"][0] = None
        with self.assertRaisesRegex(ValueError, "program stream: expected object"):
            self.select(program)

    def test_duplicate_json_keys_at_all_levels_including_ignored_fields(self):
        raw = encode(main())
        for field, duplicate in (
            (b'"programs": [', b'"programs": [], "programs": ['),
            (b'"program_id": 35856', b'"program_id": 35856, "program_id": 35856'),
            (b'"width": 1920', br'"width": 1920, "wid\u0074h": 1920'),
            (b"{}", b'{"ignored":1,"ignored":1}'),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "duplicate key"):
                select_ts_program(self.fleet, "unit3", raw.replace(field, duplicate, 1))


if __name__ == "__main__":
    unittest.main()

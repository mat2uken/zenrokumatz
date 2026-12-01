from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import load_fleet
from x96_part_metadata import check_part_metadata


# Independent fixture values: no expected EIT ID or station comes from the sidecar.
EIT_EVENT = 517
STATIONS = {
    "unit1": ("17", 35864, 32195),
    "unit2": ("BS09_0", 211, 4),
    "unit3": ("15", 35856, 32194),
}
TITLE = "別に保管した番組名"
MEDIA_PATH = "fixture-private/recording.mp4"


def part(unit, event):
    channel, sid, nid = STATIONS[unit]
    start = 1_800_000_000_000
    return {
        "schemaVersion": 1,
        "recordingId": "4d2cbc6c-f7e0-44e8-976c-583a26a104d1",
        "partId": "c5b38648-e218-49ac-bf45-2558d6ddb25d",
        "service": {"id": nid * 100_000 + sid, "serviceId": sid, "networkId": nid,
                    "type": 1, "name": "sample station",
                    "channel": {"type": "GR", "channel": channel}},
        "program": {"id": nid * 10**10 + sid * 100_000 + event, "eventId": event,
                    "serviceId": sid, "networkId": nid, "name": TITLE,
                    "startAt": start, "duration": 60_000, "isFree": True},
        "state": "complete", "partialStart": False, "partialEnd": False,
        "stopReason": "program-end", "missingFragments": 0,
        "onAir": {"eventId": event, "startAt": start, "duration": 60_000},
        "capture": {"startAt": start, "endAt": start + 60_000,
                    "programStartOffsetMs": 0, "missingHeadMs": 0},
        "media": {"relativePath": MEDIA_PATH, "width": 1920, "height": 1080,
                  "videoCodec": "h264", "audioCodec": "aac", "audioSampleRate": 48000,
                  "audioChannels": 2, "frameRateNumerator": 30, "frameRateDenominator": 1,
                  "videoBitrate": 6_000_000, "durationMs": 60_000, "frameCount": 1800},
    }


def encode(sidecar):
    return (json.dumps(sidecar, ensure_ascii=False) + "\n").encode("utf-8")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class PartMetadata(unittest.TestCase):
    def setUp(self):
        self.fleet = load_fleet()

    def check(self, sidecar, *, unit="unit3", expected_event_id=EIT_EVENT, pin=None):
        raw = encode(sidecar) if isinstance(sidecar, dict) else sidecar
        return check_part_metadata(self.fleet, unit, raw,
                                   sidecar_sha256=digest(raw) if pin is None else pin,
                                   expected_event_id=expected_event_id)

    def test_recorder_shape_matches_all_units_and_never_echoes_raw_fields(self):
        fleet_before = deepcopy(self.fleet)
        for unit, (_, sid, nid) in STATIONS.items():
            with self.subTest(unit=unit):
                sidecar = part(unit, EIT_EVENT)
                raw = encode(sidecar)
                result = self.check(raw, unit=unit, pin=digest(raw))
                self.assertEqual(set(result), {"unit", "sid", "network_id", "event_id", "program_id", "scope"})
                self.assertEqual((result["unit"], result["sid"], result["network_id"], result["event_id"],
                                  result["program_id"]), (unit, sid, nid, EIT_EVENT, sidecar["program"]["id"]))
                self.assertIn("not source, coverage, media linkage, A/V or CM proof", result["scope"])
                self.assertNotIn(TITLE, str(result))
                self.assertNotIn(MEDIA_PATH, str(result))
        self.assertEqual(self.fleet, fleet_before)

    def test_pins_must_match_the_exact_bytes_before_decoding(self):
        raw = encode(part("unit3", EIT_EVENT))
        pin = digest(raw)
        for changed in (raw + b" ", raw[:-5], b"\xff"):
            with self.subTest(changed=changed[-5:]), self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                self.check(changed, pin=pin)
        for malformed in (pin.upper(), pin + "\n", 1):
            with self.subTest(pin=malformed), self.assertRaisesRegex(ValueError, "sidecar SHA-256"):
                self.check(raw, pin=malformed)

    def test_bounded_strict_json_and_errors_do_not_echo_input(self):
        raw = encode(part("unit3", EIT_EVENT))
        for bad in (raw[:-5], b"\xff", b"{}{}", b'{"x":NaN}', b'{"x":1e999}'):
            with self.subTest(prefix=bad[:30]), self.assertRaisesRegex(ValueError, "malformed UTF-8 JSON") as cm:
                self.check(bad)
            self.assertIsNone(cm.exception.__context__)
            self.assertNotIn(TITLE, str(cm.exception))
            self.assertNotIn(MEDIA_PATH, str(cm.exception))
        for bad in (b"", raw + b" " * (1 << 20), bytearray(raw), raw.decode()):
            with self.subTest(input_type=type(bad)), self.assertRaisesRegex(ValueError, "bounded UTF-8 JSON bytes"):
                self.check(bad, pin=digest(raw))
        with self.assertRaisesRegex(ValueError, "expected object"):
            self.check(b"[]")
        # Depending on Python, the deep array may be rejected during parsing or by the schema.
        with self.assertRaises(ValueError):
            self.check(b"[" * 5000 + b"0" + b"]" * 5000)

    def test_duplicates_fail_even_when_values_match_or_fields_are_ignored(self):
        raw = encode(part("unit3", EIT_EVENT))
        for duplicated in (raw.replace(b'"schemaVersion": 1', b'"schemaVersion": 1, "schemaVersion": 1'),
                           raw.replace(b'"networkId": 32194', b'"networkId": 32194, "networkId": 32194', 1),
                           raw.replace(b'"width": 1920', b'"width": 1920, "wid\\u0074h": 1920')):
            with self.subTest(prefix=duplicated[:30]), self.assertRaisesRegex(ValueError, "duplicate field"):
                self.check(duplicated)

    def test_complete_state_and_counter_require_exact_json_types(self):
        for key, values in {"schemaVersion": (True, 2, 1.0, "1", None),
                            "state": ("partial", "Complete", True, None),
                            "partialStart": (True, 0, "false", None),
                            "partialEnd": (True, 0, "false", None),
                            "missingFragments": (False, 0.0, 1, -1, "0", None)}.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    sidecar = part("unit3", EIT_EVENT)
                    if value is None:
                        del sidecar[key]
                    else:
                        sidecar[key] = value
                    self.check(sidecar)

    def test_reject_one_seg_sid_and_wrong_network_on_either_row(self):
        for row in ("service", "program"):
            for key, wrong in (("serviceId", 0x8DF0), ("networkId", 32195)):
                sidecar = part("unit3", EIT_EVENT)
                for value in (wrong, str(sidecar[row][key]), float(sidecar[row][key]), True, None):
                    with self.subTest(row=row, key=key, value=value), self.assertRaisesRegex(ValueError, rf"{row}\.{key}"):
                        sidecar[row][key] = value
                        self.check(sidecar)
        with self.assertRaisesRegex(ValueError, "service.serviceId"):
            self.check(part("unit1", EIT_EVENT), unit="unit3")

    def test_reject_recorder_fallbacks_and_missing_persistent_id(self):
        sidecar = part("unit3", EIT_EVENT)
        # The writer gives the service fallback networkId 0, despite a configured channel.
        sidecar["service"].update(id=0, networkId=0, name="GR")
        with self.assertRaisesRegex(ValueError, "service.networkId"):
            self.check(sidecar)
        sidecar = part("unit3", EIT_EVENT)
        sidecar["program"] = {key: sidecar["program"][key] for key in ("eventId", "startAt", "duration")}
        sidecar["program"].update(id=0, name="GR")
        with self.assertRaisesRegex(ValueError, "program.serviceId"):
            self.check(sidecar)
        for value in (None, 0, -1, True, 1.0, "123"):
            sidecar = part("unit3", EIT_EVENT)
            if value is None:
                del sidecar["program"]["id"]
            else:
                sidecar["program"]["id"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "program.id"):
                self.check(sidecar)

    def test_channel_must_be_the_exact_configured_token(self):
        for unit, bad_channel in (("unit3", 15), ("unit3", "015"), ("unit2", "BS09/0"),
                                  ("unit2", "BS09-0"), ("unit2", None)):
            with self.subTest(channel=bad_channel), self.assertRaisesRegex(ValueError, "service.channel"):
                sidecar = part(unit, EIT_EVENT)
                if bad_channel is None:
                    del sidecar["service"]["channel"]
                else:
                    sidecar["service"]["channel"]["channel"] = bad_channel
                self.check(sidecar, unit=unit)

    def test_reject_wrong_eit_even_when_sidecar_is_internally_consistent_and_pinned(self):
        with self.assertRaisesRegex(ValueError, "program.eventId"):
            self.check(part("unit3", EIT_EVENT + 1))
        for value in (0, -1, 65536, True, float(EIT_EVENT), str(EIT_EVENT), None):
            with self.subTest(event=value), self.assertRaisesRegex(ValueError, "expected EIT event ID"):
                self.check(part("unit3", EIT_EVENT), expected_event_id=value)
        for value in (0, 65536, True, float(EIT_EVENT), str(EIT_EVENT), None):
            sidecar = part("unit3", EIT_EVENT)
            sidecar["program"]["eventId"] = value
            with self.subTest(event=value), self.assertRaisesRegex(ValueError, "program.eventId"):
                self.check(sidecar)

    def test_reject_unregistered_unit(self):
        with self.assertRaisesRegex(ValueError, "invalid fleet or target unit"):
            self.check(part("unit3", EIT_EVENT), unit="unit99")

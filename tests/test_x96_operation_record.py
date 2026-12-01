from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_media_geometry import FAT_SECTORS, PARTITION_START
from x96_operation_record import check_operation_record


APPROVAL_ID = "a0167250c162433abfac33cc8bc94908"
OTHER_ID = "1998fadffb94456287be46ed36738bd1"
NOW = datetime(2030, 1, 3, 4, 10, tzinfo=timezone.utc)
PINS = {f"{name}_sha256": hashlib.sha256(name.encode()).hexdigest()
        for name in ("image", "manifest", "rollback", "evidence")}


def _fleet():
    board = dict(soc="FAKE", ram_mib=256, phy_id="12345678", phy_mode="rmii",
                 dtb="fixture.dtb", dt_model="Fixture", vdec="amlogic,fixture", memory=[0, 4096])
    boards = {transport: dict(board, uboot=dict(transport=transport, usb_init=transport == "usb",
                                                usb_init_tftp=False)) for transport in ("mmc", "usb")}
    units = {}
    for index, transport in enumerate(("mmc", "usb", "mmc"), start=1):
        media = dict(sectors=500000, partition=1, fat_id=f"F123-{index:04X}")
        if transport == "mmc":
            media.update(kind="sd", cid=f"{index:032x}")
        else:
            media.update(kind="usb", usb_id="1234:5678", serial="fixture-live-usb")
        units[f"unit{index}"] = dict(board=transport, aml_dt="fake", mac=f"02:00:00:00:00:{index:02x}",
                                     host_key="SHA256:" + str(index) * 43, media=media, tuner="fake",
                                     hostname=f"fake-{index}", ipv4=f"192.0.2.{index}",
                                     service="fake", port=1234, legacy_root="ram")
    return dict(schema=1, boards=boards, units=units, nas=dict(ipv4="192.0.2.99", manager_port=1234),
                tuners={"fake": dict(usb_id="abcd:1234", cfw=False, card="local")},
                services={"fake": dict(name="Fixture", system="terrestrial", channel="1", sid=101,
                                       network_id=202, features=False)})


class OperationRecord(unittest.TestCase):
    def fixture(self, unit="unit1", action="write"):
        fleet = _fleet()
        spare = dict(fleet["units"][unit]["media"], fat_id="FACE-1234", partition=3)
        if spare["kind"] == "sd":
            spare["cid"] = "b5b1e133780c4bc19e0a17d6a76bdb3b"
        else:
            spare.update(serial="fixture-spare-usb", usb_id="abcd:1234")
        record = dict(schema=1, approval_id=APPROVAL_ID, action=action, unit=unit, release="fake-2.0",
                      registered_spare=deepcopy(spare), **PINS, approved_utc="2030-01-03T04:00:00Z",
                      expires_utc="2030-01-03T04:30:00Z")
        expected = dict(fleet=fleet, unit_id=unit, release=record["release"], action=action,
                        registered_spare=spare, **PINS, now=NOW)
        return record, expected

    def check(self, record, expected):
        raw = record if isinstance(record, bytes) else json.dumps(record).encode()
        return check_operation_record(**(dict(raw=raw, independent_pin=hashlib.sha256(raw).hexdigest())
                                         | expected))

    def test_matches_all_actions_and_media_without_echoing_or_mutating(self):
        for unit in ("unit1", "unit2"):
            for action in ("write", "trial-boot", "promote"):
                with self.subTest(unit=unit, action=action):
                    record, expected = self.fixture(unit, action)
                    expected["used_ids"] = [OTHER_ID]
                    before = deepcopy((record, expected))
                    result = self.check(record, expected)
                    self.assertEqual(result, {
                        "record_matches": True,
                        "write_authorized": False, "boot_authorized": False, "promote_authorized": False,
                        "scope": "offline comparison only; no authenticity or underlying evidence verification; "
                                 "used_ids is a caller-owned fixture, not a durable or atomic consume",
                    })
                    self.assertEqual((record, expected), before)
                    # A pure check does not atomically consume the ID.
                    self.assertEqual(self.check(record, expected), result)

    def test_matching_pin_and_spare_still_reject_an_undersized_registration(self):
        record, expected = self.fixture()
        sectors = PARTITION_START + FAT_SECTORS
        for entry in (record, expected):
            entry["registered_spare"]["sectors"] = sectors
        self.assertTrue(self.check(record, expected)["record_matches"])
        for entry in (record, expected):
            entry["registered_spare"]["sectors"] -= 1
        with self.assertRaisesRegex(ValueError, "invalid fleet, target unit or spare registration"):
            self.check(record, expected)

    def test_no_action_release_or_unit_substitution_even_with_matching_record_pin(self):
        record, expected = self.fixture()
        for field, invalid in (("action", "trial-boot"), ("action", "promote"),
                               ("action", "restore"), ("release", "fake-1.0"), ("unit_id", "unit3")):
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                self.check(record, dict(expected, **{field: invalid}))
        record["action"] = expected["action"] = "restore"
        with self.assertRaises(ValueError):
            self.check(record, expected)

    def test_release_and_unit_are_canonical_and_unit_exists_in_validated_fleet(self):
        record, expected = self.fixture()
        for unit in ("unit09", "unit9", "../../unit1", True):
            with self.subTest(unit=unit), self.assertRaisesRegex(ValueError, "registration"):
                self.check(dict(record, unit=unit), dict(expected, unit_id=unit))
        for release in ("../fake", "fake;write", "Fake-2.0", "fake "):
            with self.subTest(release=release), self.assertRaisesRegex(ValueError, "expected release"):
                self.check(dict(record, release=release), dict(expected, release=release))
        expected["fleet"]["units"]["unit3"]["media"].pop("cid")
        with self.assertRaisesRegex(ValueError, "invalid fleet"):
            self.check(record, expected)

    def test_exact_bytes_need_an_independent_matching_pin(self):
        record, expected = self.fixture()
        raw = json.dumps(record).encode()
        pin = hashlib.sha256(raw).hexdigest()
        for changed in (raw + b" ", json.dumps(dict(record, expires_utc="2030-01-03T05:30:00Z")).encode()):
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                self.check(changed, dict(expected, independent_pin=pin))
        for bad in (None, pin.upper(), pin + "\n", bytes.fromhex(pin)):
            with self.subTest(pin=bad), self.assertRaisesRegex(ValueError, "independent record SHA-256"):
                self.check(raw, dict(expected, independent_pin=bad))
        for bad in (bytearray(raw), raw.decode(), None, b"", raw + b" " * 4096):
            with self.subTest(raw_type=type(bad)), self.assertRaisesRegex(ValueError, "bounded UTF-8 JSON bytes"):
                check_operation_record(**expected, raw=bad, independent_pin=pin)

    def test_malformed_json_and_decoded_duplicate_keys_are_rejected_and_redacted(self):
        _, expected = self.fixture()
        for bad in (b"\xffSECRET", b'{"SECRET":1,', b'{"SECRET": NaN}', b'{"SECRET":1e999}',
                    br'{"SECRET":1,"SEC\u0052ET":2}', b'{"nested":{"SECRET":1,"SECRET":2}}'):
            with self.subTest(raw=bad[:64]), self.assertRaisesRegex(ValueError, "malformed JSON or duplicate") as raised:
                self.check(bad, expected)
            self.assertNotIn("SECRET", str(raised.exception))
            self.assertIsNone(raised.exception.__context__)
        # Deep arrays either fail decoding or fail schema validation, depending on Python.
        with self.assertRaises(ValueError):
            self.check(b"[" * 2000 + b"]" * 2000, expected)
        for bad in ([], None, True, "wrong type", 0):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "wrong fields"):
                self.check(bad, expected)

    def test_schema_requires_exact_keys_and_no_permissions_paths_or_commands(self):
        record, expected = self.fixture()
        for missing in record:
            incomplete = dict(record)
            del incomplete[missing]
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "wrong fields"):
                self.check(incomplete, expected)
        for extra in ("image_path", "command", "write_authorized", "boot_authorized", "promote_authorized"):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "wrong fields"):
                self.check(dict(record, **{extra: True}), expected)
        for version in (0, 2, None, True, "1", 1.0):
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.check(dict(record, schema=version), expected)

    def test_all_artifact_digests_including_trial_and_promote_evidence_are_independent(self):
        other = hashlib.sha256(b"other").hexdigest()
        for action in ("write", "trial-boot", "promote"):
            record, expected = self.fixture(action=action)
            for key, pin in PINS.items():
                for bad in (None, pin.upper(), pin + "\n", "0" * 63, other):
                    with self.subTest(action=action, key=key, bad=bad), self.assertRaisesRegex(ValueError, key):
                        self.check(dict(record, **{key: bad}), expected)
                    with self.subTest(action=action, key=key, bad=bad), self.assertRaisesRegex(ValueError, key):
                        self.check(record, dict(expected, **{key: bad}))

    def test_spare_must_match_exact_shape_and_value_on_both_sides(self):
        for unit, field in (("unit1", "cid"), ("unit2", "serial"), ("unit2", "usb_id")):
            record, expected = self.fixture(unit)
            spare = record["registered_spare"]
            for bad in (dict(spare, partition=True), dict(spare, write_authorized=False),
                        dict(spare, sectors=spare["sectors"] + 1), dict(spare, **{field: None}), None):
                with self.subTest(unit=unit, bad=bad), self.assertRaisesRegex(ValueError, "spare"):
                    self.check(dict(record, registered_spare=bad), expected)
                with self.subTest(unit=unit, bad=bad), self.assertRaisesRegex(ValueError, "spare"):
                    self.check(record, dict(expected, registered_spare=bad))
        record, expected = self.fixture()
        record["registered_spare"] = dict(record["registered_spare"], partition=True, sectors=True)
        with self.assertRaisesRegex(ValueError, "expected integer"):
            self.check(record, dict(expected, registered_spare=dict(expected["registered_spare"], partition=1)))

    def test_spare_rejects_live_cid_serial_fat_and_transport_mismatch_even_when_both_sides_agree(self):
        for unit in ("unit1", "unit2"):
            record, expected = self.fixture(unit)
            units = expected["fleet"]["units"]
            spare = expected["registered_spare"]
            other_transport = units["unit2" if unit == "unit1" else "unit3"]["media"]
            identity = {"cid": units["unit3"]["media"]["cid"]} if unit == "unit1" else {
                "serial": units["unit2"]["media"]["serial"]}
            _, wrong_transport = self.fixture("unit2" if unit == "unit1" else "unit3")
            for bad in (dict(spare, **identity), dict(spare, fat_id=other_transport["fat_id"]),
                        wrong_transport["registered_spare"]):
                with self.subTest(unit=unit, bad=bad), self.assertRaisesRegex(ValueError, "spare registration"):
                    self.check(dict(record, registered_spare=bad), dict(expected, registered_spare=bad))

    def test_approval_id_format_length_and_replay_across_actions(self):
        record, expected = self.fixture()
        for bad in ("a" * 32, APPROVAL_ID[:31], APPROVAL_ID * 2 + "f", APPROVAL_ID.upper(),
                    APPROVAL_ID + "\n", "g" + APPROVAL_ID[1:], True, None):
            with self.subTest(id=bad), self.assertRaisesRegex(ValueError, "approval_id"):
                self.check(dict(record, approval_id=bad), expected)
        self.check(dict(record, approval_id=APPROVAL_ID * 2), expected)
        for used in (APPROVAL_ID, None, {APPROVAL_ID: True}, ["malformed"], iter([APPROVAL_ID])):
            with self.subTest(used=used), self.assertRaisesRegex(ValueError, "used_ids"):
                self.check(record, dict(expected, used_ids=used))
        for action in ("write", "trial-boot", "promote"):
            for collection in (tuple, list, set, frozenset):
                with self.subTest(action=action, collection=collection), self.assertRaisesRegex(ValueError, "already used"):
                    self.check(dict(record, action=action), dict(expected, action=action,
                                                                 used_ids=collection([OTHER_ID, APPROVAL_ID])))

    def test_window_is_inclusive_at_approval_exclusive_at_expiration_and_bounded(self):
        record, expected = self.fixture()
        record["approved_utc"] = "2030-01-03T04:10:00.000001Z"
        record["expires_utc"] = "2030-01-04T04:10:00.000001Z"
        start = NOW + timedelta(microseconds=1)
        end = start + timedelta(days=1)
        for now in (start, end - timedelta(microseconds=1)):
            self.check(record, dict(expected, now=now))
        for now in (NOW, end, end + timedelta(microseconds=1)):
            with self.subTest(now=now), self.assertRaisesRegex(ValueError, "not currently valid"):
                self.check(record, dict(expected, now=now))
        for expires in (record["approved_utc"], "2030-01-03T04:00:00Z", "2030-01-04T04:10:00.000002Z"):
            with self.subTest(expires=expires), self.assertRaisesRegex(ValueError, "invalid approval window"):
                self.check(dict(record, expires_utc=expires), dict(expected, now=start))

    def test_requires_explicit_aware_utc_and_strict_rfc3339_z_dates(self):
        record, expected = self.fixture()
        for now in (NOW.replace(tzinfo=None), NOW.astimezone(timezone(timedelta(hours=9))),
                    NOW.isoformat(), None):
            with self.subTest(now=now), self.assertRaisesRegex(ValueError, "aware UTC datetime"):
                self.check(record, dict(expected, now=now))
        for field in ("approved_utc", "expires_utc"):
            for invalid in ("2030-01-03T04:00:00+00:00", "2030-01-03T04:00:00z", "2030-01-03 04:00:00Z",
                            "2030-01-03t04:00:00Z", "2030-1-03T04:00:00Z", "2030-02-29T04:00:00Z",
                            "2030-01-03T24:00:00Z", "2030-01-03T03:59:60Z", "2030-01-03T04:00Z",
                            "2030-01-03T04:00:00,1Z", "2030-01-03T04:00:00.0000001Z",
                            "2030-01-03T04:00:00Z\n", None):
                with self.subTest(field=field, invalid=invalid), self.assertRaisesRegex(ValueError, field):
                    self.check(dict(record, **{field: invalid}), expected)

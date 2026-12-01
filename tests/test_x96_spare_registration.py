from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_media_geometry import FAT_SECTORS, PARTITION_START
from x96_spare_registration import MAX_REGISTRATION, verify_spare_registration


RELEASE = "fixture-1.0"


def fixture(transports=("mmc", "usb", "mmc")):
    board = dict(soc="FAKE", ram_mib=256, phy_id="12345678", phy_mode="rmii",
                 dtb="fixture.dtb", dt_model="Fixture", vdec="amlogic,fixture", memory=[0, 4096])
    boards = {transport: dict(board, uboot=dict(transport=transport, usb_init=(transport == "usb"),
                                                usb_init_tftp=False)) for transport in ("mmc", "usb")}
    units, spares = {}, {}
    for index, transport in enumerate(transports, start=1):
        unit_id = f"unit{index}"
        media = dict(sectors=PARTITION_START + FAT_SECTORS, partition=1, fat_id=f"F123-{index:04X}")
        if transport == "mmc":
            media.update(kind="sd", cid=f"{index:032x}")
            spare = dict(media, cid=f"{index + 100:032x}")
        else:
            media.update(kind="usb", serial=f"live-usb-{index}", usb_id="1234:5678")
            spare = dict(media, serial=f"fake-spare-{index}", usb_id=f"abcd:{index:04x}")
        units[unit_id] = dict(board=transport, aml_dt="fake", mac=f"02:00:00:00:00:{index:02x}",
                              host_key="SHA256:" + str(index) * 43, media=media, tuner="fake",
                              hostname=f"fake-{index}", ipv4=f"192.0.2.{index}", service="fake",
                              port=1234, legacy_root="ram")
        spares[unit_id] = dict(spare, fat_id=f"FA12-{index:04X}")
    fleet = dict(schema=1, boards=boards, units=units, nas=dict(ipv4="192.0.2.99", manager_port=1234),
                 tuners={"fake": dict(usb_id="abcd:1234", cfw=False, card="local")},
                 services={"fake": dict(name="Fixture", system="terrestrial", channel="1", sid=101,
                                        network_id=202, features=False)})
    return fleet, dict(schema=1, release=RELEASE, units=spares)


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def verify(fleet, record, *, release=RELEASE):
    raw = record if isinstance(record, bytes) else encode(record)
    return verify_spare_registration(fleet, release, raw, registration_sha256=hashlib.sha256(raw).hexdigest())


class SpareRegistration(unittest.TestCase):
    def test_returns_only_the_exact_registered_media_without_mutating_fleet(self):
        fleet, record = fixture()
        before = deepcopy(fleet)
        record["units"] = dict(reversed(list(record["units"].items())))
        verified = verify(fleet, record)
        self.assertEqual(verified, record["units"])
        self.assertEqual(fleet, before)
        verified["unit1"]["partition"] = 4
        self.assertEqual(verify(fleet, record), record["units"])
        self.assertEqual(fleet, before)

    def test_requires_the_exact_bytes_and_an_independent_release_name(self):
        fleet, record = fixture()
        raw = encode(record)
        pin = hashlib.sha256(raw).hexdigest()
        self.assertEqual(verify_spare_registration(fleet, RELEASE, raw, registration_sha256=pin), record["units"])
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            verify_spare_registration(fleet, RELEASE, raw + b"\n", registration_sha256=pin)
        for bad_pin in (None, "", pin.upper(), "0" * 63):
            with self.subTest(pin=bad_pin), self.assertRaisesRegex(ValueError, "independent registration SHA-256"):
                verify_spare_registration(fleet, RELEASE, raw, registration_sha256=bad_pin)
        with self.assertRaisesRegex(ValueError, "release mismatch"):
            verify(fleet, record, release="wrong-release")
        record["release"] = "bad/release"
        with self.assertRaisesRegex(ValueError, "expected release"):
            verify(fleet, record, release=record["release"])

    def test_bounds_raw_bytes_before_parse(self):
        fleet, record = fixture()
        raw = encode(record).ljust(MAX_REGISTRATION)
        self.assertEqual(verify(fleet, raw), record["units"])
        with self.assertRaisesRegex(ValueError, "bounded"):
            verify(fleet, raw + b" ")
        for candidate in (b"", bytearray(encode(record)), encode(record).decode()):
            with self.subTest(data_type=type(candidate)), self.assertRaisesRegex(ValueError, "bounded"):
                verify_spare_registration(fleet, RELEASE, candidate, registration_sha256="0" * 64)

    def test_rejects_duplicate_keys_at_every_depth_and_malformed_json_without_echoing(self):
        fleet, record = fixture()
        raw = encode(record)
        for label, bad in (
            ("root", raw.replace(b'"schema":1', b'"schema":0,"schema":1')),
            ("units", raw.replace(b'"unit1":{', b'"unit1":null,"unit1":{')),
            ("media", raw.replace(b'"partition":1', b'"partition":2,"partition":1', 1)),
            ("UTF-8", b'{"fixture-secret":"' + bytes((255,)) + b'"}'),
            ("malformed", b'{"fixture-secret":'),
            ("object", b'["fixture-secret"]'),
            ("nonfinite", raw.replace(b'"schema":1', b'"schema":NaN')),
            ("depth", b'{"fixture-secret":' + b"[" * 2000 + b"]" * 2000 + b"}"),
        ):
            # Deeply nested input may fail in the decoder or in the schema check.
            message = "spare registration:" if label == "depth" else "JSON object"
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, message) as caught:
                    verify(fleet, bad)
                self.assertNotIn("fixture-secret", str(caught.exception))
                self.assertIsNone(caught.exception.__context__)

    def test_rejects_other_schema_versions_and_extra_fields_at_any_depth(self):
        fleet, record = fixture()
        for schema in (0, 2, "1", True, 1.0):
            with self.subTest(schema=schema), self.assertRaisesRegex(ValueError, "schema"):
                verify(fleet, dict(record, schema=schema))
        for level in ("record", "units", "media", "media-value"):
            altered = deepcopy(record)
            units = altered["units"]
            if level == "media-value":
                units["unit2"]["serial"] = {"fixture-secret": True}
            else:
                {"record": altered, "units": units, "media": units["unit2"]}[level]["fixture-secret"] = {}
            with self.subTest(level=level):
                with self.assertRaises(ValueError) as caught:
                    verify(fleet, altered)
                self.assertNotIn("fixture-secret", str(caught.exception))
                self.assertIsNone(caught.exception.__context__)

    def test_demands_exactly_the_three_units_on_both_sides(self):
        fleet, record = fixture()
        for side in ("fleet", "record", "both"):
            for extra in (False, True):
                with self.subTest(side=side, extra=extra), self.assertRaisesRegex(ValueError, "units"):
                    candidate_fleet, candidate_record = (fixture(("mmc", "usb", "mmc", "mmc")) if extra
                                                         else fixture(("mmc", "usb")))
                    verify(fleet if side == "record" else candidate_fleet,
                           record if side == "fleet" else candidate_record)
        altered = deepcopy(record)
        altered["units"]["unit03"] = altered["units"].pop("unit3")
        with self.assertRaisesRegex(ValueError, "units"):
            verify(fleet, altered)

    def test_fleet_must_be_fully_valid_and_errors_must_not_echo_unknown_references(self):
        fleet, record = fixture()
        fleet["units"]["unit3"]["service"] = "fixture-secret"
        with self.assertRaisesRegex(ValueError, "invalid fleet") as caught:
            verify(fleet, record)
        self.assertNotIn("fixture-secret", str(caught.exception))
        self.assertIsNone(caught.exception.__context__)

    def test_applies_live_identity_fat_geometry_and_transport_exclusions(self):
        fleet, record = fixture()
        for label, unit, replacement in (
            ("live SD", "unit3", {"cid": fleet["units"]["unit1"]["media"]["cid"]}),
            ("live USB with different VID/PID", "unit2", {"serial": fleet["units"]["unit2"]["media"]["serial"]}),
            ("live FAT on other transport", "unit1", {"fat_id": fleet["units"]["unit2"]["media"]["fat_id"]}),
            ("undersized", "unit1", {"sectors": PARTITION_START + FAT_SECTORS - 1}),
            ("wrong transport", "unit1", record["units"]["unit2"]),
            ("boolean partition", "unit1", {"partition": True}),
        ):
            altered = deepcopy(record)
            altered["units"][unit] = (dict(replacement) if label == "wrong transport"
                                      else dict(altered["units"][unit], **replacement))
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, f"registered medium for {unit}"):
                verify(fleet, altered)

    def test_requires_mbr_slot_one_for_each_spare(self):
        fleet, record = fixture()
        for unit in record["units"]:
            for partition in (2, 3, 4):
                altered = deepcopy(record)
                altered["units"][unit]["partition"] = partition
                with self.subTest(unit=unit, partition=partition), self.assertRaisesRegex(ValueError, "first MBR"):
                    verify(fleet, altered)

    def test_rejects_reused_physical_identity_even_with_different_fat_or_usb_ids(self):
        fleet, record = fixture()
        record["units"]["unit3"]["cid"] = record["units"]["unit1"]["cid"]
        with self.assertRaisesRegex(ValueError, "duplicate spare physical identity"):
            verify(fleet, record)
        fleet, record = fixture(("usb", "usb", "mmc"))
        usb1, usb2 = (record["units"][unit] for unit in ("unit1", "unit2"))
        self.assertNotEqual(usb1["usb_id"], usb2["usb_id"])
        usb2["serial"] = usb1["serial"]
        with self.assertRaisesRegex(ValueError, "duplicate spare physical identity"):
            verify(fleet, record)

    def test_fat_id_is_unique_even_across_transports(self):
        fleet, record = fixture()
        record["units"]["unit2"]["fat_id"] = record["units"]["unit1"]["fat_id"]
        with self.assertRaisesRegex(ValueError, "duplicate spare FAT ID"):
            verify(fleet, record)


if __name__ == "__main__":
    unittest.main()

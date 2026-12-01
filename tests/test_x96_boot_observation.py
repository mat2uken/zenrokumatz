import copy
from itertools import permutations
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_boot_observation import check_observation, parse_handoff
from x96_fleet import load_fleet


PIN = "1234567890abcdef" * 4
CMDLINE = ("console=ttyAML0,115200n8 earlycon rdinit=/init panic=0 "
           "x96.unit=unit1 x96.release=common-1.2 x96.aml_dt=g12a_u212_2g "
           f"x96.manifest_sha256={PIN}")


class BootHandoff(unittest.TestCase):
    def test_parses_unquoted_cmdline_and_one_procfs_newline(self):
        self.assertEqual(parse_handoff("  " + CMDLINE + "  \n"), {
            "unit": "unit1", "release": "common-1.2", "aml_dt": "g12a_u212_2g",
            "manifest_sha256": PIN,
        })

    def test_required_args_are_exactly_once(self):
        for token in (arg for arg in CMDLINE.split() if arg.startswith(("x96.", "rdinit="))):
            with self.subTest(token=token, error="missing"), self.assertRaises(ValueError):
                parse_handoff(" ".join(arg for arg in CMDLINE.split() if arg != token))
            with self.subTest(token=token, error="duplicate"), self.assertRaises(ValueError):
                parse_handoff(CMDLINE + " " + token)

    def test_rejects_alt_root_init_unknown_namespace_and_argument_tricks(self):
        for extra in ("root=PARTUUID=other", "init=/bin/sh", "root", "init", "x96.future=1",
                      "x96.aml-dt=g12a_u212_2g", "rdinit=/wrong", "rdinit", "rdinit=",
                      "initcall_blacklist=populate_rootfs", "panic=8", "earlycon", "console=tty0",
                      'param="has root=/dev/sda1"', '"root"=/dev/sda1', "'init'=/bin/sh",
                      "param=\\root", "-- root=/dev/sda1", "note=one\ttwo", "note=three\0",
                      "note=space\u00a0hidden", "\n", "x96."):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                parse_handoff(CMDLINE + " " + extra + "\n")
        for old, new in (("rdinit=/init", "rdinit=/init.other"), ("unit1", "unit01"),
                         ("common-1.2", "../common"), ("g12a_u212_2g", ""), (PIN, "ABC")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                parse_handoff(CMDLINE.replace(old, new))
        for value in (None, 1, True, CMDLINE.encode()):
            with self.subTest(kind=type(value)), self.assertRaises(ValueError):
                parse_handoff(value)


class BootObservation(unittest.TestCase):
    def setUp(self):
        self.fleet = load_fleet()

    def fixture(self, name):
        unit = self.fleet["units"][name]
        handoff = parse_handoff(f"rdinit=/init x96.unit={name} x96.release=common-1.2 "
                                f"x96.aml_dt={unit['aml_dt']} x96.manifest_sha256={PIN}")
        board = self.fleet["boards"][unit["board"]]
        tuner = self.fleet["tuners"][unit["tuner"]]["usb_id"]
        whole, devnums = {"unit1": ("/dev/mmcblk0", ("179:1", "179:2")),
                          "unit2": ("/dev/sdb", ("8:17", "8:18")),
                          "unit3": ("/dev/mmcblk1", ("179:33", "179:34"))}[name]
        media = unit["media"]
        prefix = whole + ("p" if media["kind"] == "sd" else "")
        parent = {key: value for key, value in media.items() if key not in ("fat_id", "partition")}
        parent.update(device=whole, partitions=[
            dict(device=f"{prefix}1", devnum=devnums[0], index=1, fat_id=media["fat_id"],
                 fstype="vfat", start_sectors=2048, sectors=262144),
            dict(device=f"{prefix}2", devnum=devnums[1], index=2, fat_id=None,
                 fstype="ext4", start_sectors=264192, sectors=8192),
        ])
        observed = dict(schema=1, root_fs="rootfs", swap_devices=[], soc=board["soc"],
                        model=board["dt_model"], mac=unit["mac"], phy_id=board["phy_id"],
                        tuners=["1d6b:0002", tuner], parents=[parent])
        return handoff, observed

    def check(self, handoff, observed):
        return check_observation(self.fleet, handoff, observed)

    def test_all_three_registered_units_resolve_only_the_target_partition(self):
        for name, device, devnum, unrelated in (
                ("unit1", "/dev/mmcblk0p1", "179:1", "unit3"),
                ("unit2", "/dev/sdb1", "8:17", "unit1"),
                ("unit3", "/dev/mmcblk1p1", "179:33", "unit2")):
            with self.subTest(unit=name):
                handoff, observed = self.fixture(name)
                observed["parents"].insert(0, self.fixture(unrelated)[1]["parents"][0])
                observed["parents"][1]["partitions"].reverse()
                self.assertEqual(self.check(handoff, observed), {"device": device, "devnum": devnum})

    def test_all_six_cross_unit_observations_fail_with_a_valid_handoff(self):
        for expected, actual in permutations(("unit1", "unit2", "unit3"), 2):
            handoff, _ = self.fixture(expected)
            _, observed = self.fixture(actual)
            with self.subTest(expected=expected, actual=actual), self.assertRaises(ValueError):
                self.check(handoff, observed)

    def test_mixed_identity_fields_and_wrong_aml_dt_fail_independently(self):
        handoff, observed = self.fixture("unit1")
        foreign_handoff, foreign = self.fixture("unit3")
        for key in ("soc", "model", "phy_id", "mac", "tuners", "parents"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.check(handoff, {**observed, key: foreign[key]})
        with self.assertRaisesRegex(ValueError, "aml_dt"):
            self.check({**handoff, "aml_dt": foreign_handoff["aml_dt"]}, observed)
        with self.assertRaises(ValueError):
            self.check({**handoff, "unit": "unit99"}, observed)
        with self.assertRaises(ValueError):
            self.check({**handoff, "manifest_sha256": 0}, observed)

    def test_registered_tuner_must_be_unique_and_no_other_registered_tuner_present(self):
        handoff, observed = self.fixture("unit1")
        hub, tuner = observed["tuners"]
        other = self.fixture("unit2")[1]["tuners"][1]
        for tuners in ([hub], [other], [tuner, tuner], [tuner, hub, other], [tuner, "invalid"]):
            with self.subTest(tuners=tuners), self.assertRaises(ValueError):
                self.check(handoff, {**observed, "tuners": tuners})

    def test_duplicate_cid_or_serial_stops_before_filtering_capacity_id_or_partition(self):
        for name, different_size, different_vidpid in (
                ("unit1", False, False), ("unit1", True, False),
                ("unit2", False, False), ("unit2", True, False), ("unit2", False, True)):
            handoff, observed = self.fixture(name)
            target = observed["parents"][0]
            duplicate = {**target, "device": "/dev/mmcblk1" if name == "unit1" else "/dev/sdc",
                         "partitions": [], "sectors": target["sectors"] + different_size}
            if different_vidpid:
                duplicate["usb_id"] = "1234:5678"
            observed["parents"].append(duplicate)
            with self.subTest(unit=name, size=different_size, vidpid=different_vidpid), self.assertRaisesRegex(
                    ValueError, "exactly one registered physical medium"):
                self.check(handoff, observed)

    def test_fat_candidate_on_a_different_parent_or_duplicated_is_rejected(self):
        for target_also_has_fat in (True, False):
            handoff, observed = self.fixture("unit1")
            target = observed["parents"][0]["partitions"][0]
            foreign = self.fixture("unit3")[1]["parents"][0]
            foreign["partitions"][0]["fat_id"] = target["fat_id"]
            observed["parents"].append(foreign)
            if not target_also_has_fat:
                target["fat_id"] = "ABCD-1234"
            with self.subTest(duplicate=target_also_has_fat), self.assertRaisesRegex(ValueError, "FAT ID"):
                self.check(handoff, observed)

    def test_partition_name_and_index_cannot_be_mixed_between_physical_parents(self):
        for name, wrong_devices in (("unit1", ("/dev/mmcblk1p2", "/dev/mmcblk0p3")),
                                    ("unit2", ("/dev/sdc2", "/dev/sdb3"))):
            handoff, observed = self.fixture(name)
            child = observed["parents"][0]["partitions"][1]
            for wrong_device in wrong_devices:
                child["device"] = wrong_device
                with self.subTest(device=wrong_device), self.assertRaisesRegex(ValueError, "physical parent and index"):
                    self.check(handoff, observed)

    def test_partition_geometry_and_identity_must_be_exact(self):
        handoff, good = self.fixture("unit1")
        for key, wrong in (("fat_id", "ABCD-1234"), ("fstype", "ext4"), ("sectors", 262143),
                           ("start_sectors", 2049), ("devnum", "179:01"), ("devnum", "179:-1"),
                           ("devnum", "4096:1"), ("devnum", "8:1048576")):
            observed = copy.deepcopy(good)
            observed["parents"][0]["partitions"][0][key] = wrong
            with self.subTest(key=key, wrong=wrong), self.assertRaises(ValueError):
                self.check(handoff, observed)
        cases = ({"device": "/dev/mmcblk0p3", "index": 3}, {"devnum": "179:2"})
        for change in cases:
            observed = copy.deepcopy(good)
            observed["parents"][0]["partitions"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(handoff, observed)
        good["parents"][0]["partitions"][1]["start_sectors"] -= 1
        with self.assertRaisesRegex(ValueError, "overlaps"):
            self.check(handoff, good)

    def test_missing_or_mismatched_media_evidence_fails_for_sd_and_usb(self):
        for name, key, wrong in (("unit1", "cid", "a" * 32), ("unit2", "serial", "DIFFERENT"),
                                 ("unit2", "usb_id", "1234:5678")):
            handoff, observed = self.fixture(name)
            parent = observed["parents"][0]
            for field in (key, "sectors", "partitions", "device"):
                missing = {attr: item for attr, item in parent.items() if attr != field}
                with self.subTest(unit=name, missing=field), self.assertRaises(ValueError):
                    self.check(handoff, {**observed, "parents": [missing]})
            for parents in ([], [{**parent, "partitions": []}], [{**parent, key: wrong}],
                            [{**parent, "sectors": parent["sectors"] + 1}]):
                with self.subTest(unit=name, key=key), self.assertRaises(ValueError):
                    self.check(handoff, {**observed, "parents": parents})

    def test_observation_is_strict_at_all_levels(self):
        handoff, observed = self.fixture("unit1")
        for key, wrong in (("schema", True), ("schema", "1"), ("root_fs", "ext4"),
                           ("swap_devices", ["/dev/sda2"]), ("swap_devices", ()),
                           ("tuners", "3275:0080"), ("parents", {}), ("soc", ["G12A"]),
                           ("phy_id", 1803301), ("unexpected", True)):
            with self.subTest(key=key, wrong=wrong), self.assertRaises(ValueError):
                self.check(handoff, {**observed, key: wrong})
        for key in observed:
            with self.subTest(missing=key), self.assertRaises(ValueError):
                self.check(handoff, {name: value for name, value in observed.items() if name != key})
        for change in ({"partitions": {}}, {"sectors": True}, {"extra": []}, {"cid": 1}):
            parent = {**observed["parents"][0], **change}
            with self.subTest(parent_change=change), self.assertRaises(ValueError):
                self.check(handoff, {**observed, "parents": [parent]})
        for change in ({"index": True}, {"start_sectors": "2048"}, {"sectors": 262144.0},
                       {"device": ["/dev/mmcblk0p1"]}, {"devnum": 179}, {"fat_id": None},
                       {"fstype": None}, {"extra": []}):
            parent = observed["parents"][0]
            part = {**parent["partitions"][0], **change}
            with self.subTest(partition_change=change), self.assertRaises(ValueError):
                self.check(handoff, {**observed, "parents": [{**parent, "partitions": [part]}]})


if __name__ == "__main__":
    unittest.main()

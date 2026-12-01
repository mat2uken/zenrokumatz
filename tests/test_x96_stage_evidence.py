from copy import deepcopy
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import load_fleet
from x96_media_geometry import FAT_SECTORS, PARTITION_START
from x96_stage_evidence import check_stage_medium


def parent_for(media, slot=0):
    sd = media["kind"] == "sd"
    whole = f"/dev/mmcblk{slot}" if sd else f"/dev/sd{chr(ord('a') + slot)}"
    start = 32 * slot if sd else 16 * slot
    major = 179 if sd else 8
    sibling = 3 if media["partition"] == 2 else 2
    parent = {key: value for key, value in media.items() if key not in ("fat_id", "partition")}
    parts = []
    for index, fstype, fat_id, sector, size in (
            (media["partition"], "vfat", media["fat_id"], PARTITION_START, FAT_SECTORS),
            (sibling, "ext4", None, PARTITION_START + FAT_SECTORS, 1024)):
        parts.append(dict(device=f"{whole}{'p' if sd else ''}{index}", devnum=f"{major}:{start + index}",
                          index=index, fat_id=fat_id, fstype=fstype, start_sectors=sector, sectors=size))
    return dict(parent, device=whole, devnum=f"{major}:{start}", partitions=parts)


def append_parent(report, parent, sequence):
    report["parents"].append(parent)
    report["disk_sequences"].update({row["device"]: sequence for row in (parent, *parent["partitions"])})


class StageEvidence(unittest.TestCase):
    def setUp(self):
        self.fleet = load_fleet()
        for index, unit in enumerate(self.fleet["units"].values(), start=1):
            media = unit["media"]
            media["fat_id"] = f"ABCD-{index:04X}"
            if media["kind"] == "sd":
                media["cid"] = f"{index:032x}"
            else:
                media.update(serial=f"live-usb-{index}", usb_id="1234:5678")

    def fixture(self, unit="unit1"):
        spare = dict(self.fleet["units"][unit]["media"], fat_id="AABB-1234", partition=1)
        if spare["kind"] == "sd":
            spare["cid"] = "f" * 32
        else:
            spare.update(serial="spare-usb-1", usb_id="1234:abcd")
        report = dict(schema=1, parents=[], disk_sequences={}, root_devnum="0:7",
                      mounts=["0:7"], swap=[], holders=[])
        append_parent(report, parent_for(spare), 22)
        return spare, report

    def check(self, spare, report, unit="unit1"):
        return check_stage_medium(self.fleet, unit, spare, report)

    def test_selects_registered_spare_on_each_transport_and_redacts_without_mutation(self):
        for unit in self.fleet["units"]:
            with self.subTest(unit=unit):
                spare, report = self.fixture(unit)
                selected = report["parents"][0]["partitions"][0]
                live = parent_for(self.fleet["units"][unit]["media"], slot=1)
                append_parent(report, live, 23)
                report["root_devnum"] = live["partitions"][1]["devnum"]
                report["mounts"].append(report["root_devnum"])
                report["swap"].append(live["partitions"][0]["devnum"])
                report["holders"].append(live["devnum"])
                report["parents"].reverse()
                before = deepcopy((self.fleet, spare, report))
                outcome = self.check(spare, report, unit)
                self.assertEqual(outcome, dict(
                    unit=unit, device=selected["device"], devnum=selected["devnum"],
                    disk_sequence=22, write_authorized=False))
                self.assertIs(outcome["write_authorized"], False)
                self.assertEqual((self.fleet, spare, report), before)

    def test_registration_requires_room_for_the_entire_fixed_boot_partition(self):
        spare, report = self.fixture()
        sectors = PARTITION_START + FAT_SECTORS
        parent = report["parents"][0]
        sibling = parent["partitions"].pop()
        del report["disk_sequences"][sibling["device"]]
        parent["sectors"] = sectors
        self.assertFalse(self.check(dict(spare, sectors=sectors), report)["write_authorized"])
        parent["sectors"] -= 1
        with self.assertRaisesRegex(ValueError, "smaller than the fixed FAT image geometry"):
            self.check(dict(spare, sectors=sectors - 1), report)

    def test_accepts_canonical_virtual_root_disjoint_from_spare(self):
        spare, report = self.fixture()
        self.assertIs(self.check(spare, report)["write_authorized"], False)

    def test_stops_for_each_usage_on_whole_device_selected_fat_or_sibling(self):
        for usage in ("root_devnum", "mounts", "swap", "holders"):
            for node in ("whole", "fat", "sibling"):
                spare, report = self.fixture()
                parent = report["parents"][0]
                row = {"whole": parent, "fat": parent["partitions"][0],
                       "sibling": parent["partitions"][1]}[node]
                if usage == "root_devnum":
                    report[usage] = row["devnum"]
                    report["mounts"].append(row["devnum"])
                else:
                    report[usage].append(row["devnum"])
                with self.subTest(usage=usage, node=node), self.assertRaisesRegex(ValueError, "descendant"):
                    self.check(spare, report)

    def test_refuses_every_live_identity_and_fat_id_even_with_plausible_observation(self):
        for live_unit, row in self.fleet["units"].items():
            live = row["media"]
            # Use a different target unit for the same-transport SD; USB is the same target.
            target = {"unit1": "unit3", "unit2": "unit2", "unit3": "unit1"}[live_unit]
            spare, report = self.fixture(target)
            report["parents"].clear()
            report["disk_sequences"].clear()
            append_parent(report, parent_for(live), 22)
            with self.subTest(live_unit=live_unit, conflict="complete row"), self.assertRaisesRegex(ValueError, "physical identity"):
                self.check(live, report, target)
            key = "cid" if live["kind"] == "sd" else "serial"
            conflicting = dict(spare, **{key: live[key]})  # unique FAT and, for USB, different VID:PID
            with self.subTest(live_unit=live_unit, conflict="identity"), self.assertRaisesRegex(ValueError, "physical identity"):
                self.check(conflicting, report, target)
            # FAT IDs conflict across transports, not only with the unit's own transport.
            other_transport = "unit1" if live["kind"] == "usb" else "unit2"
            spare, report = self.fixture(other_transport)
            with self.subTest(live_unit=live_unit, conflict="FAT ID"), self.assertRaisesRegex(ValueError, "registered fleet FAT ID"):
                self.check(dict(spare, fat_id=live["fat_id"]), report, other_transport)
            report["parents"][0]["partitions"][1].update(fstype="vfat", fat_id=live["fat_id"])
            with self.subTest(live_unit=live_unit, conflict="sibling FAT ID"), self.assertRaisesRegex(ValueError, "partition of the spare"):
                self.check(spare, report, other_transport)

    def test_rejects_wrong_unit_transport_and_incomplete_or_untyped_registration(self):
        spare, report = self.fixture("unit2")
        with self.assertRaisesRegex(ValueError, "transport"):
            self.check(spare, report, "unit1")
        for unit in ("unit9", "unit02", None, True):
            with self.subTest(unit=unit), self.assertRaises(ValueError):
                self.check(spare, report, unit)
        for bad in (None, "spare-usb-1", {"kind": "usb"}, dict(spare, partition=True),
                    dict(spare, usb_id=1234), dict(spare, authorized=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.check(bad, report, "unit2")

    def test_rejects_mismatched_physical_record_fat_or_geometry(self):
        changes = (("parent", {"serial": "other-usb"}), ("parent", {"usb_id": "abcd:1234"}),
                   ("parent", {"sectors": 99999999}), ("part", {"fat_id": "1234-AABB"}),
                   ("part", {"fstype": "ext4"}), ("part", {"start_sectors": PARTITION_START + 1}),
                   ("part", {"sectors": FAT_SECTORS - 1}), ("part", {"index": 3, "device": "/dev/sda3"}),
                   ("sibling", {"start_sectors": PARTITION_START + FAT_SECTORS - 1}))
        for node, change in changes:
            spare, report = self.fixture("unit2")
            parent = report["parents"][0]
            {"parent": parent, "part": parent["partitions"][0], "sibling": parent["partitions"][1]}[node].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(spare, report, "unit2")

    def test_duplicate_physical_identity_or_fat_is_ambiguous_before_size_filter(self):
        for duplicate in ("identity", "fat"):
            spare, report = self.fixture("unit2")
            other = dict(spare, sectors=spare["sectors"] + 1, usb_id="abcd:1234")
            if duplicate == "identity":
                other["fat_id"] = "1234-ABCD"
            else:
                other["serial"] = "other-usb"
            append_parent(report, parent_for(other, slot=1), 23)
            with self.subTest(duplicate=duplicate), self.assertRaisesRegex(ValueError, "exactly one|one registered FAT"):
                self.check(spare, report, "unit2")

    def test_path_devnum_and_sequence_are_one_coherent_topology(self):
        for case in ("duplicate path", "overlap devnum", "reused devnum", "reused sequence",
                     "inconsistent sequence", "missing whole sequence", "missing part sequence",
                     "extra sequence", "missing whole devnum", "invalid whole devnum"):
            spare, report = self.fixture()
            parent = report["parents"][0]
            part = parent["partitions"][0]
            other = parent_for(self.fleet["units"]["unit3"]["media"], slot=1)
            if case == "duplicate path":
                other = dict(parent)
            elif case == "overlap devnum":
                parent["devnum"] = part["devnum"]
            elif case == "reused devnum":
                other["devnum"] = part["devnum"]
            elif case == "inconsistent sequence":
                report["disk_sequences"][part["device"]] = 23
            elif case == "missing whole sequence":
                del report["disk_sequences"][parent["device"]]
            elif case == "missing part sequence":
                del report["disk_sequences"][part["device"]]
            elif case == "extra sequence":
                report["disk_sequences"]["/dev/mmcblk9"] = 77
            elif case == "missing whole devnum":
                del parent["devnum"]
            elif case == "invalid whole devnum":
                parent["devnum"] = "0179:00"
            append_parent(report, other, 22 if case == "reused sequence" else 23)
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.check(spare, report)

    def test_report_has_exact_shape_and_rejects_false_or_malformed_usage_evidence(self):
        spare, good = self.fixture()
        for missing in good:
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                self.check(spare, {key: value for key, value in good.items() if key != missing})
        for key, wrong in (("schema", True), ("schema", "1"), ("parents", {}), ("parents", []),
                           ("parents", [None]), ("parents", [dict(good["parents"][0], unused=True)]),
                           ("disk_sequences", []), ("root_devnum", "4096:0"), ("root_devnum", "0:1048576"),
                           ("root_devnum", "0:07"), ("root_devnum", "0:8"), ("mounts", []),
                           ("mounts", ["0:7", "0:7"]), ("swap", [True]), ("swap", ["8:0", "8:0"]),
                           ("holders", {}), ("holders", ["/dev/sda"]), ("holders", ["8:0", "8:0"]),
                           ("write_authorized", True), ("operator_approved", True)):
            with self.subTest(key=key, wrong=wrong), self.assertRaises(ValueError):
                self.check(spare, {**good, key: wrong})
        for wrong in (True, False, 22.0, "22", 0, -1, 2**64):
            report = dict(good, disk_sequences={path: wrong for path in good["disk_sequences"]})
            with self.subTest(sequence=wrong), self.assertRaises(ValueError):
                self.check(spare, report)


if __name__ == "__main__":
    unittest.main()

import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_boot_observation import check_observation
from x96_fleet import load_fleet
from x96_linux_media import collect_disk_sequence, collect_parent_snapshot, collect_parents


class LinuxMedia(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name) / "sys"
        for path in ("class/block", "dev/block", "devices", "bus/usb", "bus/scsi"):
            (self.root / path).mkdir(parents=True)
        self.fleet = load_fleet()
        self.calls = []
        self.signatures = {}

    def attr(self, where, **values):
        where.mkdir(parents=True, exist_ok=True)
        for name, value in values.items():
            (where / name).write_text(f"{value}\n", encoding="ascii")

    def link(self, source, target):
        source.unlink(missing_ok=True)
        source.symlink_to(os.path.relpath(target, source.parent))

    def block(self, where, devnum, size, **attrs):
        self.attr(where, dev=devnum, size=size, **attrs)
        self.link(self.root / "class/block" / where.name, where)
        self.link(self.root / "dev/block" / devnum, where)
        return where

    def mmc(self, name, devnum, size, cid=None, seq=42):
        host = name.removeprefix("mmcblk")
        card = self.root / f"devices/platform/fe02{host}000.mmc/mmc_host/mmc{host}/mmc{host}:0001"
        self.attr(card, type="MMC" if cid is None else "SD")
        if cid is not None:
            self.attr(card, cid=cid)
        disk = self.block(card / "block" / name, devnum, size, diskseq=seq)
        self.link(disk / "device", card)
        return disk

    def usb(self, name, devnum, size, serial, usb_id, port=1, seq=53):
        hub = self.root / "devices/platform/usb-controller/usb1"
        self.attr(hub, uevent="DEVTYPE=usb_device", serial="ROOT_HUB_SERIAL",
                  idVendor="1d6b", idProduct="0002")
        peripheral = hub / f"1-{port}"
        interface = peripheral / f"1-{port}:1.0"
        vendor, product = usb_id.split(":")
        self.attr(peripheral, uevent="DEVTYPE=usb_device\nPRODUCT=1/2/3",
                  idVendor=vendor, idProduct=product)
        if serial is not None:
            self.attr(peripheral, serial=serial)
        self.attr(interface, uevent="DEVTYPE=usb_interface")
        for node in (hub, peripheral, interface):
            self.link(node / "subsystem", self.root / "bus/usb")
        path = interface / f"host{port}/target{port}:0:0/{port}:0:0:0"
        disk = self.block(path / "block" / name, devnum, size, diskseq=seq)
        self.attr(path, uevent="DEVTYPE=scsi_device")
        self.link(path / "subsystem", self.root / "bus/scsi")
        self.link(disk / "device", path)
        return disk, peripheral

    def sata(self, name, devnum, size):
        path = self.root / "devices/platform/ahci/ata1/host0/target0:0:0/0:0:0:0"
        self.attr(path, uevent="DEVTYPE=scsi_device")
        self.link(path / "subsystem", self.root / "bus/scsi")
        return self.block(path / "block" / name, devnum, size)

    def partition(self, disk, index, devnum, fstype, fat_id, start=2048, size=262144):
        connector = "p" if disk.name.startswith("mmc") else ""
        part = self.block(disk / f"{disk.name}{connector}{index}", devnum, size,
                          start=start, partition=index)
        self.signatures[f"/dev/{part.name}", devnum] = fstype, fat_id
        return part

    def probe(self, device, devnum):
        self.calls.append((device, devnum))
        return self.signatures[device, devnum]

    def unit_disks(self):
        for name, device, diskdev, partdev in (
                ("unit1", "mmcblk0", "179:0", "179:1"),
                ("unit2", "sdb", "8:16", "8:17"),
                ("unit3", "mmcblk1", "179:32", "179:33")):
            media = self.fleet["units"][name]["media"]
            if media["kind"] == "sd":
                disk = self.mmc(device, diskdev, media["sectors"], media["cid"])
            else:
                disk, _ = self.usb(device, diskdev, media["sectors"], media["serial"], media["usb_id"])
            part = self.partition(disk, 1, partdev, "vfat", media["fat_id"].lower())
            yield name, disk, part, partdev

    def observe(self, name, parents):
        unit = self.fleet["units"][name]
        board = self.fleet["boards"][unit["board"]]
        handoff = dict(unit=name, release="common-1", aml_dt=unit["aml_dt"], manifest_sha256="a" * 64)
        observed = dict(schema=1, root_fs="rootfs", swap_devices=[], soc=board["soc"],
                        model=board["dt_model"], mac=unit["mac"], phy_id=board["phy_id"],
                        tuners=[self.fleet["tuners"][unit["tuner"]]["usb_id"]], parents=parents)
        return check_observation(self.fleet, handoff, observed)

    def test_three_variants_resolve_with_mixed_parents(self):
        registered = list(self.unit_disks())
        unknown = self.partition(registered[0][1], 2, "179:2", "unknown", None, start=264192)
        self.partition(registered[1][1], 2, "8:18", "ext4", None, start=264192)
        emmc = self.mmc("mmcblk2", "179:64", 8000000)
        emmc_part = self.partition(
            emmc, 1, "179:65", "vfat", self.fleet["units"]["unit1"]["media"]["fat_id"])
        sata = self.sata("sda", "8:0", 1000000)
        self.partition(sata, 1, "8:1", "ext4", None)
        parents, sequences = collect_parent_snapshot(self.root, self.probe)
        self.assertEqual(sequences, {"/dev/mmcblk0p1": 42, "/dev/mmcblk0p2": 42,
                                     "/dev/mmcblk1p1": 42, "/dev/sdb1": 53, "/dev/sdb2": 53})
        self.assertEqual(self.calls, [("/dev/mmcblk0p1", "179:1"), (f"/dev/{unknown.name}", "179:2"),
                                      ("/dev/mmcblk1p1", "179:33"), ("/dev/sdb1", "8:17"),
                                      ("/dev/sdb2", "8:18")])
        with self.assertRaisesRegex(ValueError, "path/devnum"):
            collect_disk_sequence(self.root, f"/dev/{emmc_part.name}", "179:65")
        self.assertEqual(len(parents), 3)
        for name, disk, part, devnum in registered:
            with self.subTest(unit=name):
                expected = dict(device=f"/dev/{part.name}", devnum=devnum)
                self.assertEqual(self.observe(name, parents), expected)
                self.assertEqual(collect_disk_sequence(self.root, **expected),
                                 int((disk / "diskseq").read_text()))

    def test_repeated_usb_serial_and_fat_are_not_filtered(self):
        registered = list(self.unit_disks())
        usb = self.fleet["units"]["unit2"]["media"]
        extra, _ = self.usb("sdc", "8:32", 1000000, usb["serial"], "1234:5678", port=2)
        parents = collect_parents(self.root, self.probe)
        self.assertEqual(parents[-1]["device"], f"/dev/{extra.name}")
        self.assertEqual(parents[-1]["partitions"], [])
        with self.assertRaisesRegex(ValueError, "exactly one registered physical medium"):
            self.observe("unit2", parents)
        sd = self.fleet["units"]["unit1"]["media"]
        part = registered[2][2]
        self.signatures[f"/dev/{part.name}", "179:33"] = "vfat", sd["fat_id"]
        with self.assertRaisesRegex(ValueError, "FAT ID"):
            self.observe("unit1", collect_parents(self.root, self.probe))

    def test_nearest_serial_is_required_even_without_partitions(self):
        self.usb("sda", "8:0", 1000000, None, "1234:5678")
        with self.assertRaisesRegex(ValueError, "serial"):
            collect_parents(self.root, self.probe)
        self.assertEqual(self.calls, [])

    def test_malformed_usb_device_cannot_fall_back_to_root_hub(self):
        _, peripheral = self.usb("sda", "8:0", 1000000, "FLASH_SERIAL", "1234:5678")
        (peripheral / "uevent").unlink()
        (peripheral / "subsystem").unlink()
        with self.assertRaisesRegex(ValueError, "USB interface lacks"):
            collect_parents(self.root, self.probe)

    def test_class_resolution_rejects_outside_same_name_and_virtual(self):
        disk = self.mmc("mmcblk0", "179:0", 1000000, "a" * 32)
        part = self.partition(disk, 1, "179:1", "vfat", "aaaa-bbbb")
        alias = self.root / "class/block" / part.name
        outside = self.root.parent / "devices" / "block" / part.name
        self.attr(outside, dev="179:1", partition=1, size=262144, start=2048)
        # The intermediate hop itself escapes even if it then links back inside.
        self.link(outside.parent / "back-inside", part)
        for target in (outside, outside.parent / "back-inside",
                       self.root / "devices/virtual/block" / part.name):
            if self.root in target.parents:
                self.attr(target, dev="179:1")
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "escapes|physical"):
                self.link(alias, target)
                collect_parents(self.root, self.probe)
        self.assertEqual(self.calls, [])

    def test_partition_direct_parent_and_devnum_alias_must_agree(self):
        disk = self.mmc("mmcblk0", "179:0", 1000000, "a" * 32)
        part = self.partition(disk, 1, "179:1", "vfat", "aaaa-bbbb")
        fake = disk.parent / "different-parent" / part.name
        self.attr(fake, dev="179:1", partition=1, size=262144, start=2048)
        self.link(self.root / "dev/block/179:1", fake)
        with self.assertRaisesRegex(ValueError, "devnum alias"):
            collect_parents(self.root, self.probe)
        self.link(self.root / "class/block" / part.name, fake)
        with self.assertRaisesRegex(ValueError, "direct disk parent"):
            collect_parents(self.root, self.probe)
        self.assertEqual(self.calls, [])

    def test_class_cannot_omit_real_partition(self):
        disk = self.mmc("mmcblk0", "179:0", 1000000, "a" * 32)
        part = self.partition(disk, 1, "179:1", "vfat", "aaaa-bbbb")
        (self.root / "class/block" / part.name).unlink()
        with self.assertRaisesRegex(ValueError, "listings differ"):
            collect_parents(self.root, self.probe)
        self.assertEqual(self.calls, [])

    def test_attribute_symlink_or_special_file_is_not_opened(self):
        disk = self.mmc("mmcblk0", "179:0", 1000000, "a" * 32)
        part = self.partition(disk, 1, "179:1", "vfat", "aaaa-bbbb")
        attr = part / "size"
        outside = self.root.parent / "not-an-attribute"
        outside.write_text("262144\n")
        self.link(attr, outside)
        with self.assertRaisesRegex(ValueError, "regular sysfs attribute"):
            collect_parents(self.root, self.probe)
        attr.unlink()
        os.mkfifo(attr)
        with self.assertRaisesRegex(ValueError, "regular sysfs attribute"):
            collect_parents(self.root, self.probe)
        self.assertEqual(self.calls, [])

    def test_canonical_bounds_and_exact_partition_index(self):
        disk = self.mmc("mmcblk0", "179:0", 1000000, "a" * 32)
        part = self.partition(disk, 1, "179:1", "vfat", "aaaa-bbbb")
        for path, attr, bad, good in (
                (part, "dev", "179:01", "179:1"), (part, "dev", "4096:1", "179:1"),
                (part, "dev", "179:1048576", "179:1"), (part, "partition", "2", "1"),
                (part, "partition", "01", "1"), (part, "start", "+2048", "2048"),
                (part, "size", "998000", "262144"), (part, "size", "0", "262144"),
                (part, "size", "262144 ", "262144"), (disk, "size", 2**63, "1000000"),
                (disk, "diskseq", "0", "42"), (disk, "diskseq", 2**64, "42")):
            with self.subTest(attr=attr, bad=bad), self.assertRaises(ValueError):
                self.attr(path, **{attr: bad})
                collect_parents(self.root, self.probe)
            self.attr(path, **{attr: good})
        self.assertEqual(self.calls, [])

    def test_diskseq_detects_reenumeration_even_with_same_names_and_devnums(self):
        disk = self.mmc("mmcblk0", "179:0", 1000000, "a" * 32)
        self.partition(disk, 1, "179:1", "vfat", "aAbB-cCdD")
        self.assertEqual(collect_disk_sequence(self.root, "/dev/mmcblk0p1", "179:1"), 42)

        def reenumerate(device, devnum):
            self.attr(disk, diskseq=43)
            return self.probe(device, devnum)

        with self.assertRaisesRegex(ValueError, "changed during partition probing"):
            collect_parents(self.root, reenumerate)
        self.assertEqual(collect_disk_sequence(self.root, "/dev/mmcblk0p1", "179:1"), 43)
        with self.assertRaisesRegex(ValueError, "path/devnum"):
            collect_disk_sequence(self.root, "/dev/mmcblk0p1", "179:2")
        with self.assertRaisesRegex(ValueError, "invalid value"):
            collect_disk_sequence(self.root, "/dev/disk/by-uuid/AABB-CCDD", "179:1")

    def test_probe_rejects_malformed_results_and_propagates_error(self):
        disk = self.mmc("mmcblk0", "179:0", 1000000, "a" * 32)
        self.partition(disk, 1, "179:1", "vfat", "aaaa-bbbb")
        for result in (None, ["vfat", "AAAA-BBBB"], (None, None), ("vfat", None),
                       ("vfat", "AAAA-bbbg"), ("ext4", "AAAA-BBBB"), ("unknown", "AAAA-BBBB"),
                       ("fat32", None), ("msdos", None)):
            with self.subTest(result=result), self.assertRaises(ValueError):
                collect_parents(self.root, lambda *_: result)

        def failed_probe(*_):
            raise OSError("read failed")

        with self.assertRaisesRegex(OSError, "read failed"):
            collect_parents(self.root, failed_probe)


if __name__ == "__main__":
    unittest.main()

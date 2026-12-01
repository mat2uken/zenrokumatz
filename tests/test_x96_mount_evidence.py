from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_mount_evidence import check_mount_evidence, check_mount_unchanged, parse_mountinfo

BASE = "22 1 0:1 / / rw - rootfs rootfs rw\n"
FAT = ("23 22 179:1 / /run/x96boot ro,nosuid,nodev,noexec,relatime "
       "- vfat /dev/mmcblk0p1 ro,fmask=0022,dmask=0022\n")
FDINFO = "pos:\t0\nflags:\t02300000\nmnt_id:\t23\nino:\t1\n"
TARGET = {"target": "/run/x96boot", "device": "/dev/mmcblk0p1",
          "devnum": "179:1", "fd_devnum": "179:1", "disk_sequence": 100}


class MountEvidenceTests(unittest.TestCase):
    def check(self, mount=BASE + FAT, fdinfo=FDINFO, **changes):
        return check_mount_evidence(mount, fdinfo, **(TARGET | changes))

    def test_correct_partition_bound_to_open_readonly_fat(self):
        m = self.check()
        self.assertEqual((m.row.mount_id, m.row.devnum, m.disk_sequence), (23, "179:1", 100))
        check_mount_unchanged(m, self.check(mount=BASE + FAT + "24 22 0:7 / /dev rw - devtmpfs udev rw\n"))

    def test_same_device_name_and_number_can_be_reused(self):
        first = self.check()
        with self.assertRaisesRegex(ValueError, "changed"):
            check_mount_unchanged(first, self.check(disk_sequence=101))
        with self.assertRaisesRegex(ValueError, "changed"):
            check_mount_unchanged(first, self.check(mount=BASE + FAT.replace("23 ", "25 ", 1),
                                                   fdinfo=FDINFO.replace("mnt_id:\t23", "mnt_id:\t25")))

    def test_mounted_wrong_device_or_open_fd_selected_elsewhere_fails(self):
        for fat, fd, opts in ((FAT.replace("179:1", "179:2"), FDINFO, {}),
                              (FAT.replace("mmcblk0p1", "mmcblk1p1"), FDINFO, {}),
                              (FAT.replace("22 179:1 / /run", "22 179:1 /sub /run"), FDINFO, {}),
                              (FAT.replace("vfat", "ext4"), FDINFO, {}),
                              (FAT, FDINFO.replace("mnt_id:\t23", "mnt_id:\t31"), {}),
                              (FAT, FDINFO, {"fd_devnum": "0:13"}),
                              (FAT, FDINFO + "mnt_id:\t23\n", {}),
                              (FAT, FDINFO, {"disk_sequence": True})):
            with self.subTest(fat=fat, fd=fd, opts=opts), self.assertRaises(ValueError):
                self.check(BASE + fat, fd, **opts)

    def test_requires_both_readonly_and_noexec_nosuid_nodev_private(self):
        for alt in (FAT.replace("ro,nosuid", "rw,nosuid"), FAT.replace("ro,fmask", "rw,fmask"),
                    FAT.replace(",nodev", ""), FAT.replace(",nosuid", ""), FAT.replace(",noexec", ""),
                    FAT.replace(" - vfat", " shared:1 - vfat"), FAT.replace(" - vfat", " master:1 - vfat")):
            with self.subTest(alt=alt), self.assertRaisesRegex(ValueError, "private read-only FAT"):
                self.check(BASE + alt)

    def test_no_stack_alias_or_submount_hiding_a_file(self):
        for extra in (FAT.replace("23 ", "41 ", 1),
                      "44 22 179:1 / /alias rw - vfat /dev/mmcblk0p1 rw\n",
                      "44 23 0:7 / /run/x96boot/manifest.json rw - tmpfs tmpfs rw\n"):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.check(BASE + FAT + extra)

    def test_decodes_linux_mountinfo_path_escapes_without_reinterpreting_them(self):
        line = r"44 22 0:7 /work\134040 /tmp/my\040dir rw - tmpfs tmpfs rw"
        row, = parse_mountinfo(line)
        self.assertEqual(row.root, r"/work\040")
        self.assertEqual(row.target, "/tmp/my dir")
        for variant in (line.replace(r"\040dir", r"\013dir"), line.replace(r"my\040dir", "trailing\\"),
                        BASE + BASE, "99", BASE + "\n"):
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                parse_mountinfo(variant)


if __name__ == "__main__":
    unittest.main()

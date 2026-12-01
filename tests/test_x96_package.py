import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from test_x96_artifacts import archive, kernel_fixture, uimage
from x96_artifacts import LAB_INIT, hash_file
from x96_fleet import load_fleet
from x96_package import package


class PackageLab(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.common, self.out = root / "common", root / "out"
        self.common.mkdir()
        self.out.mkdir()
        self.fleet = load_fleet()
        (self.common / "Image").write_bytes(kernel_fixture())
        for board in self.fleet["boards"].values():
            (self.common / board["dtb"]).write_bytes(board["dtb"].encode())
        self.make_rootfs(LAB_INIT.read_bytes())

    def make_rootfs(self, init, **extra):
        elf = bytes((127, 69, 76, 70, 2, 1)) + bytes(12) + bytes((183, 0)) + bytes(44)
        payload = archive({"init": init, "bin/busybox": elf,
                           "etc/x96/os-id": ("a" * 64 + "\n").encode(), **extra})
        (self.common / "rootfs.cpio.gz").write_bytes(payload)
        (self.common / "rootfs.cpio.uboot").write_bytes(uimage(payload))
        sums = self.common / "SHA256SUMS"
        sums.write_text("".join(f"{hash_file(p)}  {p.name}\n" for p in sorted(self.common.iterdir()) if p != sums))

    def fake_pack(self, directory, names, target, _fat_id):
        self.assertEqual(set(p.name for p in directory.iterdir()), {"manifest.json", *names.values()})
        target.write_bytes(b"candidate")

    def fake_verify(self, fleet, unit, release, target, image_hash, manifest_hash):
        self.assertEqual(target.name, f"x96max-{unit}-{release}.img")
        return {"image_sha256": image_hash, "manifest_sha256": manifest_hash}

    def test_three_labels_have_expected_dtbs_and_identical_kernel_and_rootfs(self):
        with (patch("x96_package.pack_fat", side_effect=self.fake_pack),
              patch("x96_package.verify_release", side_effect=self.fake_verify)):
            result = package(self.fleet, "test1", self.common, self.out)
        self.assertFalse(result["deployable"])
        self.assertEqual(set(result["units"]), set(self.fleet["units"]))
        payload_hashes = set()
        dtbs = set()
        for unit in result["units"]:
            directory = self.out / "test1" / unit
            record = json.loads((directory / "manifest.json").read_text())
            self.assertEqual(record["unit"], unit)
            dtbs.add(record["files"]["dtb"]["name"])
            payload_hashes.add(tuple(record["files"][role]["sha256"] for role in ("kernel", "rootfs")))
        self.assertEqual(len(dtbs), 3)
        self.assertEqual(len(payload_hashes), 1)

    def test_runtime_rootfs_cannot_be_packaged_as_lab_only(self):
        self.make_rootfs(b"#!/bin/sh\nexec /sbin/init\n")
        with patch("x96_package.pack_fat") as pack, self.assertRaisesRegex(ValueError, "not the lab-only"):
            package(self.fleet, "test1", self.common, self.out)
        pack.assert_not_called()
        self.assertFalse(list(self.out.iterdir()))

    def test_normal_fallback_is_rejected_even_with_the_exact_lab_init(self):
        self.make_rootfs(LAB_INIT.read_bytes(), **{"sbin/init": b"normal"})
        with patch("x96_package.pack_fat") as pack, self.assertRaisesRegex(ValueError, "shell fallback"):
            package(self.fleet, "test1", self.common, self.out)
        pack.assert_not_called()

    def test_failed_staging_does_not_publish_any_release(self):
        def fail_on_last(fleet, unit, *args):
            self.assertFalse((self.out / "test1").exists())
            if unit == "unit3":
                raise ValueError("rejected")
            return self.fake_verify(fleet, unit, *args)

        with (patch("x96_package.pack_fat", side_effect=self.fake_pack),
              patch("x96_package.verify_release", side_effect=fail_on_last) as verify,
              self.assertRaisesRegex(ValueError, "rejected")):
            package(self.fleet, "test1", self.common, self.out)
        self.assertEqual(verify.call_count, 3)
        self.assertFalse(list(self.out.iterdir()))


if __name__ == "__main__":
    unittest.main()

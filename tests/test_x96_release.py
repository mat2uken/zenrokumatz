import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from test_x96_artifacts import archive, kernel_fixture, uimage
from x96_fleet import load_fleet
from x96_artifacts import LAB_INIT
from x96_release import MANIFEST, boot_offset, expected_paths, public_lab_config, verify_release, verify_spare_lab


def valid_image():
    sectors = 262144
    boot = bytearray(1048576 + 512)
    boot[450] = 0x0c
    struct.pack_into("<II", boot, 454, 2048, sectors)
    boot[510:512] = bytes((0x55, 0xaa))
    bpb = 1048576
    struct.pack_into("<HBHB", boot, bpb + 11, 512, 1, 32, 2)
    struct.pack_into("<II", boot, bpb + 32, sectors, 2048)
    struct.pack_into("<I", boot, bpb + 44, 2)
    boot[bpb + 66] = 0x29
    fat_id = load_fleet()["units"]["unit3"]["media"]["fat_id"]
    struct.pack_into("<I", boot, bpb + 67, int(fat_id.replace("-", ""), 16))
    boot[bpb + 510:bpb + 512] = bytes((0x55, 0xaa))
    return boot, (2048 + sectors) * 512


def sha(data):
    return hashlib.sha256(data).hexdigest()


def spare_document(fleet, release):
    units = {}
    for i, (uid, unit) in enumerate(fleet["units"].items(), 1):
        spare = dict(unit["media"], fat_id=f"F1F1-{i:04X}", partition=1)
        if spare["kind"] == "sd":
            spare["cid"] = f"{i + 240:032x}"
        else:
            spare.update(usb_id="cafe:1234", serial=f"fictional-spare-{i}")
        units[uid] = spare
    return {"schema": 1, "release": release, "units": units}


class CompleteImageGate(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.image = Path(root.name) / "x96max-unit3-candidate.img"
        self.fleet = load_fleet()
        self.unit_id = "unit3"
        self.release = "candidate"
        raw, size = valid_image()
        with self.image.open("wb") as handle:
            handle.write(raw)
            handle.truncate(size)
        with self.image.open("rb") as handle:
            self.digest = hashlib.file_digest(handle, "sha256").hexdigest()
        unit = self.fleet["units"][self.unit_id]
        self.names = expected_paths(self.unit_id, self.fleet["boards"][unit["board"]])
        self.os_id = "a" * 64
        self.bundle = {"unit": self.unit_id, "release": self.release, "os_id": self.os_id}
        self.fat = {self.names["kernel"]: kernel_fixture(),
                    self.names["dtb"]: b"dummy",
                    self.names["rootfs"]: uimage(archive({"etc/x96/os-id": (self.os_id + "\n").encode(), "init": b"exit"})),
                    self.names["config"]: json.dumps(self.bundle).encode()}
        self.manifest = {key: unit[key] for key in ("board", "media", "aml_dt", "mac", "host_key", "tuner")}
        self.manifest.update(schema=1, unit=self.unit_id, release=self.release, os_id=self.os_id)
        self.set_hashes()

    def set_hashes(self):
        self.manifest["files"] = {role: {"name": name, "bytes": len(self.fat[name]), "sha256": sha(self.fat[name])}
                                  for role, name in self.names.items()}
        self.fat[MANIFEST] = json.dumps(self.manifest).encode()
        self.manifest_sha = sha(self.fat[MANIFEST])

    def fake_reader(self, command, *args):
        if command == "mdir":
            self.assertEqual(args, ("-a", "-b", "::/"))
            return ["::/" + name for name in self.fat]
        self.assertEqual(command, "mcopy")
        self.assertTrue(args[0].startswith("::/"))
        Path(args[1]).write_bytes(self.fat[args[0][3:]])
        return []

    def open_mock_fat(self, image, offset):
        self.assertNotEqual(image, self.image)
        self.assertEqual(offset, 1048576)
        return self.fake_reader

    def verify(self):
        with patch("x96_release.offline_mtools", side_effect=self.open_mock_fat), patch("x96_release.check_dtb"):
            return verify_release(self.fleet, self.unit_id, self.release, self.image, self.digest, self.manifest_sha)

    def spare(self):
        registration = spare_document(self.fleet, self.release)
        medium = registration["units"][self.unit_id]
        raw = json.dumps(registration).encode()
        with self.image.open("r+b") as stream:
            stream.seek(1048576 + 67)
            stream.write(struct.pack("<I", int(medium["fat_id"].replace("-", ""), 16)))
        with self.image.open("rb") as stream:
            self.digest = hashlib.file_digest(stream, "sha256").hexdigest()
        self.manifest["media"] = medium
        self.bundle = public_lab_config(self.unit_id, self.fleet["units"][self.unit_id], self.release, self.os_id)
        self.fat[self.names["config"]] = json.dumps(self.bundle).encode()
        busybox = b"\x7fELF\x02\x01" + bytes(12) + struct.pack("<H", 183) + bytes(44)
        self.fat[self.names["rootfs"]] = uimage(archive({"etc/x96/os-id": (self.os_id + "\n").encode(),
                                                         "bin/busybox": busybox, "init": LAB_INIT.read_bytes()}))
        paths = {"kernel": "Image", "dtb": self.fleet["boards"][self.manifest["board"]]["dtb"],
                 "rootfs": "rootfs.cpio.uboot"}
        self.common_sums = "".join(f"{sha(self.fat[self.names[role]])}  {name}\n" for role, name in paths.items()).encode()
        self.manifest.update(spare_registration_sha256=sha(raw), common_sums_sha256=sha(self.common_sums))
        self.set_hashes()
        return raw

    def verify_spare(self, raw, pin=None, common_pin=None):
        sums = getattr(self, "common_sums", b"f" * 64 + b"  Image\n")
        with patch("x96_release.offline_mtools", side_effect=self.open_mock_fat), patch("x96_release.check_dtb"):
            return verify_spare_lab(self.fleet, self.unit_id, self.release, self.image, self.digest, self.manifest_sha,
                                    registration=raw, registration_sha256=sha(raw) if pin is None else pin,
                                    common_sums=sums, common_sums_sha256=sha(sums) if common_pin is None else common_pin)

    def test_spare_profile_exactly_binds_bpb_manifest_and_registration(self):
        raw = self.spare()
        result = self.verify_spare(raw)
        self.assertFalse(result["write_authorized"])
        self.assertFalse(result["deployable"])
        self.assertEqual(result["spare_registration_sha256"], sha(raw))
        with self.assertRaisesRegex(ValueError, "FAT volume ID"):
            self.verify()
        self.manifest["media"] = dict(self.manifest["media"], cid="f" * 32)
        self.set_hashes()
        with self.assertRaisesRegex(ValueError, "manifest.media"):
            self.verify_spare(raw)

    def test_spare_profile_does_not_reinterpret_a_live_fat(self):
        original_image = self.image.read_bytes()[:1048576 + 512]
        raw = self.spare()
        with self.image.open("r+b") as f:
            f.write(original_image)
            f.seek(0)
            self.digest = hashlib.file_digest(f, "sha256").hexdigest()
        with self.assertRaisesRegex(ValueError, "FAT volume ID"):
            self.verify_spare(raw)

    def test_spare_profile_requires_independent_sha_and_exact_public_configuration(self):
        raw = self.spare()
        with self.assertRaises(ValueError):
            self.verify_spare(raw, pin="0" * 64)
        for invalid in (dict(self.bundle, schema=True), dict(self.bundle, purpose="runtime", private="fiction"),
                        dict(self.bundle, foo="unexpected")):
            self.fat[self.names["config"]] = json.dumps(invalid).encode()
            self.set_hashes()
            with self.assertRaises(ValueError):
                self.verify_spare(raw)

    def test_spare_profile_never_accepts_a_normal_init(self):
        raw = self.spare()
        self.fat[self.names["rootfs"]] = uimage(archive({"etc/x96/os-id": (self.os_id + "\n").encode(),
                                                         "init": b"exec /sbin/init"}))
        self.set_hashes()
        with self.assertRaisesRegex(ValueError, "independently pinned common export"):
            self.verify_spare(raw)

    def test_repinning_selected_image_cannot_change_the_other_registered_rows(self):
        raw = self.spare()
        self.assertEqual(self.verify_spare(raw)["common_sums_sha256"], sha(self.common_sums))
        changed = json.loads(raw)
        changed["units"]["unit1"]["fat_id"] = "F1F1-1234"
        with self.assertRaisesRegex(ValueError, "manifest differs from its independent registration"):
            self.verify_spare(json.dumps(changed).encode())
        with self.assertRaisesRegex(ValueError, "export sums differ from the independent"):
            self.verify_spare(raw, common_pin="0" * 64)

    def test_duplicate_public_config_key_does_not_disclose_its_name(self):
        raw = self.spare()
        self.fat[self.names["config"]] = b'{"not-for-output":1,"not-for-output":2}'
        self.set_hashes()
        with self.assertRaises(ValueError) as failure:
            self.verify_spare(raw)
        self.assertNotIn("not-for-output", str(failure.exception))

    def test_offline_result_never_authorizes_write(self):
        result = self.verify()
        self.assertFalse(result["write_authorized"])
        self.assertEqual(result["unit"], "unit3")
        with self.image.open("rb") as stream:
            stream.seek(1048576)
            expected = hashlib.file_digest(stream, "sha256").hexdigest()
        self.assertEqual(result["fat_partition"],
                         {"offset": 1048576, "bytes": self.image.stat().st_size - 1048576, "sha256": expected})

    def test_changed_image_is_rejected_before_opening_fat(self):
        self.digest = "0" * 64
        with patch("x96_release.offline_mtools") as read, self.assertRaisesRegex(ValueError, "independent release"):
            verify_release(self.fleet, self.unit_id, self.release, self.image, self.digest, self.manifest_sha)
        read.assert_not_called()

    def test_extra_partition_is_rejected(self):
        with self.image.open("r+b") as handle:
            handle.seek(466)
            handle.write(bytes((0x83,)))
        with self.assertRaisesRegex(ValueError, "one FAT32"):
            boot_offset(self.image)

    def test_smaller_candidate_partition_is_not_valid_for_boot_profile(self):
        with self.image.open("r+b") as handle:
            handle.seek(458)
            handle.write(struct.pack("<I", 131072))
            handle.truncate((2048 + 131072) * 512)
        with self.assertRaisesRegex(ValueError, "128 MiB"):
            boot_offset(self.image)

    def test_known_volume_id_is_required_in_fat_bpb(self):
        with self.assertRaisesRegex(ValueError, "FAT volume ID"):
            boot_offset(self.image, "1111-2222")

    def test_old_or_wrong_cid_rejected_even_if_hashes_match(self):
        self.manifest["media"] = dict(self.manifest["media"], cid="f" * 32)
        self.set_hashes()
        with self.assertRaisesRegex(ValueError, "manifest.media"):
            self.verify()

    def test_manifest_does_not_treat_boolean_partition_as_integer(self):
        self.manifest["media"] = dict(self.manifest["media"], partition=True)
        self.set_hashes()
        with self.assertRaisesRegex(ValueError, "manifest.media.partition"):
            self.verify()

    def test_extra_dtb_is_rejected_even_with_correct_members(self):
        self.fat["unit2-other.dtb"] = b"dtb"
        with self.assertRaisesRegex(ValueError, "file set"):
            self.verify()

    def test_bad_config_instance_rejected_after_all_hashes_pass(self):
        self.bundle["unit"] = "unit2"
        self.fat[self.names["config"]] = json.dumps(self.bundle).encode()
        self.set_hashes()
        with self.assertRaisesRegex(ValueError, "individual config"):
            self.verify()

    def test_config_hash_mismatch_does_not_disclose_contents(self):
        self.fat[self.names["config"]] = b"sensitive data"
        with self.assertRaisesRegex(ValueError, "length or SHA-256 mismatch"):
            self.verify()

    def test_rootfs_carrying_credentials_is_rejected_after_all_hashes_pass(self):
        self.fat[self.names["rootfs"]] = uimage(archive({"etc/x96/os-id": (self.os_id + "\n").encode(),
                                                         "init": b"exit",
                                                         "etc/default/bcas-linux": b"secret"}))
        self.set_hashes()
        with self.assertRaisesRegex(ValueError, "contains machine credentials"):
            self.verify()


if __name__ == "__main__":
    unittest.main()

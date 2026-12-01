import gzip
import hashlib
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_artifacts import initial_rootfs, legacy_sums, verify_export
from x96_fleet import load_fleet


def newc_member(name, data=b"", mode=stat.S_IFREG | 0o644):
    key = name.encode() + bytes(1)
    fields = (1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(key), 0)
    prefix = b"070701" + "".join(f"{value:08x}" for value in fields).encode() + key
    return prefix + bytes(-len(prefix) % 4) + data + bytes(-len(data) % 4)


def archive(files):
    return gzip.compress(b"".join(newc_member(name, data, stat.S_IFREG | (0o755 if name in ("init", "bin/busybox") else 0o644))
                                  for name, data in files.items())
                         + newc_member("TRAILER!!!", mode=0), mtime=0)


def uimage(payload):
    def header(crc):
        return struct.pack(">7I4B32s", 0x27051956, crc, 0, len(payload), 0, 0, zlib.crc32(payload),
                           5, 22, 3, 0, b"test")
    return header(zlib.crc32(header(0))) + payload


def kernel_fixture():
    raw = bytearray(8192)
    struct.pack_into("<Q", raw, 16, 8192)
    raw[56:60] = b"ARMd"
    return bytes(raw)


class BootArtifactTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.path = Path(sandbox.name)
        self.fleet = load_fleet()
        self.cfw_override = "PIX_CFW_CHANNEL=BS9/0x4090\n"

    def setup_export(self, selected, source=None):
        unit = self.fleet["units"][source or selected]
        service = self.fleet["services"][unit["service"]]
        channel = service["channel"] if service["system"] == "terrestrial" else "9"
        defaults = f'PIX_TUNER={unit["tuner"]}\nPIX_CHANNEL={channel}\nPIX_SYSTEM={service["system"]}\n'
        if service["system"] == "bs":
            defaults += self.cfw_override
        payload = archive({"etc/hostname": unit["hostname"].encode(),
                           "etc/default/pix-stream-linux": defaults.encode()})
        (self.path / "rootfs.cpio.gz").write_bytes(payload)
        (self.path / "rootfs.cpio.uboot").write_bytes(uimage(payload))
        (self.path / "Image").write_bytes(kernel_fixture())
        (self.path / self.fleet["boards"][self.fleet["units"][selected]["board"]]["dtb"]).write_bytes(b"dtb")
        self.sums()

    def sums(self):
        manifest = self.path / "SHA256SUMS"
        manifest.write_text("".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
                                    for p in sorted(self.path.iterdir()) if p != manifest))

    @patch("x96_artifacts.check_dtb")
    def test_export_checks_the_actual_wrapped_rootfs_on_each_pair(self, dtb):
        for target in self.fleet["units"]:
            for source in self.fleet["units"]:
                with self.subTest(target=target, source=source):
                    self.setup_export(target, source)
                    if target == source:
                        self.assertIn("rootfs.cpio.uboot", verify_export(self.fleet, target, self.path))
                    else:
                        with self.assertRaisesRegex(ValueError, "rootfs identity or channel"):
                            verify_export(self.fleet, target, self.path)

    @patch("x96_artifacts.check_dtb")
    def test_correct_channel_number_does_not_excuse_wrong_cfw_override(self, dtb):
        self.cfw_override = "PIX_CFW_CHANNEL=BS15/0x40f1\n"
        self.setup_export("unit2")
        with self.assertRaisesRegex(ValueError, "CFW channel/TSID"):
            verify_export(self.fleet, "unit2", self.path)

    @patch("x96_artifacts.check_dtb")
    def test_same_manifest_does_not_excuse_a_different_gzip(self, dtb):
        self.setup_export("unit1")
        (self.path / "rootfs.cpio.gz").write_bytes(archive({"etc/hostname": b"x96max-p3"}))
        self.sums()
        with self.assertRaisesRegex(ValueError, "separate gzip differs"):
            verify_export(self.fleet, "unit1", self.path)

    def test_changed_or_extra_uimage_bytes_are_detected(self):
        self.setup_export("unit1")
        path = self.path / "rootfs.cpio.uboot"
        path.write_bytes(path.read_bytes() + b"!")
        with self.assertRaisesRegex(ValueError, "payload size/CRC"):
            initial_rootfs(path)
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            verify_export(self.fleet, "unit1", self.path)

    def test_manifest_rejects_traversal_and_case_collisions(self):
        path = self.path / "SHA256SUMS"
        path.write_text("0" * 64 + "  ../foo\n")
        with self.assertRaisesRegex(ValueError, "filename"):
            legacy_sums(path)
        path.write_text("0" * 64 + "  Image\n" + "f" * 64 + "  image\n")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            legacy_sums(path)

    @patch("x96_artifacts.check_dtb")
    def test_symlink_export_artifact_is_rejected(self, dtb):
        self.setup_export("unit3")
        path = self.path / "Image"
        path.unlink()
        path.symlink_to(self.path / "SHA256SUMS")
        with self.assertRaisesRegex(ValueError, "expected regular file"):
            verify_export(self.fleet, "unit3", self.path)


if __name__ == "__main__":
    unittest.main()

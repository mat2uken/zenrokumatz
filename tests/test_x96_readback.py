import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_block_fd import BlockFDEvidence
from x96_media_geometry import FAT_BYTES, FAT_OFFSET
from x96_readback import verify_partition_readback


class ReadBackTests(unittest.TestCase):
    def setUp(self):
        self.data = b"boot" * 1024
        self.fixture = tempfile.TemporaryFile()
        self.addCleanup(self.fixture.close)
        self.fixture.write(self.data)
        self.fixture.truncate(FAT_BYTES)
        self.fixture.flush()
        self.fixture.seek(0)
        digest = hashlib.file_digest(self.fixture, "sha256").hexdigest()
        self.fixture.seek(19)
        self.selection = object()
        self.expected = {"offset": FAT_OFFSET, "bytes": FAT_BYTES, "sha256": digest}
        self.device = BlockFDEvidence("/dev/mmcblk0p1", "179:1", 42, FAT_BYTES)

    def readback(self, expected=None):
        return verify_partition_readback(self.selection, self.fixture.fileno(), self.expected if expected is None else expected)

    def test_exact_bytes_are_read_from_same_fd_without_changing_caller_position(self):
        checks = []

        def validate(selection, fd):
            self.assertIs(selection, self.selection)
            self.assertNotEqual(fd, self.fixture.fileno())
            self.assertEqual(os.fstat(fd), os.fstat(self.fixture.fileno()))
            checks.append(fd)
            return self.device

        with patch("x96_readback.validate_block_fd", side_effect=validate):
            result = self.readback()
        self.assertEqual(checks, [checks[0]] * 2)
        self.assertEqual(self.fixture.tell(), 19)
        self.assertEqual(result["sha256"], self.expected["sha256"])
        self.assertFalse(result["write_authorized"])
        self.assertFalse(result["boot_authorized"])

    def test_wrong_geometry_never_reads(self):
        smaller = BlockFDEvidence(self.device.device, self.device.devnum, 42, FAT_BYTES - 512)
        with (patch("x96_readback.validate_block_fd", return_value=smaller),
              patch("x96_readback.os.pread") as read, self.assertRaisesRegex(ValueError, "byte length differs")):
            self.readback()
        read.assert_not_called()

    def test_read_back_does_not_accept_extra_fields_or_bad_pins_before_dup(self):
        for invalid in (dict(self.expected, offset=0), dict(self.expected, bytes=True),
                        dict(self.expected, bytes=513), dict(self.expected, sha256="not-a-hash"),
                        dict(self.expected, other=42)):
            with self.subTest(invalid=invalid), patch("x96_readback.os.dup") as duplicate, self.assertRaises(ValueError):
                self.readback(invalid)
            duplicate.assert_not_called()

    def test_short_read_bad_hash_and_reenumeration_refuse_success(self):
        with patch("x96_readback.validate_block_fd", return_value=self.device):
            self.fixture.truncate(512)
            with self.assertRaisesRegex(ValueError, "short partition"):
                self.readback()
            self.fixture.truncate(FAT_BYTES)
            with self.assertRaisesRegex(ValueError, "SHA-256 differs"):
                self.readback()
        other = BlockFDEvidence(self.device.device, self.device.devnum, 43, self.device.size_bytes)
        with (patch("x96_readback.validate_block_fd", side_effect=[self.device, other]),
              self.assertRaisesRegex(ValueError, "changed during read-back")):
            self.readback()


if __name__ == "__main__":
    unittest.main()

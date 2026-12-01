import errno
from dataclasses import replace
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import test_x96_boot_observation as observation
import x96_block_fd as block_fd
from x96_boot_observation import LinuxBootSelection
from x96_linux_boot import select_linux_boot_fixture


class BlockFDTests(unittest.TestCase):
    fd = 21
    device = "/dev/mmcblk1p1"
    devnum = "179:33"
    sequence = 0xFEDCBA9876543210
    sectors = 262144
    get_diskseq = 0x80081280
    get_size64 = 0x80081272
    o_path = 0o10000000

    def setUp(self):
        self.part = {"device": self.device, "devnum": self.devnum, "sectors": self.sectors}
        self.parts = [self.part, {"device": "/dev/mmcblk1p2", "devnum": "179:34", "sectors": 500}]
        self.selection = LinuxBootSelection(
            {"parents": [{"device": "/dev/mmcblk1", "sectors": 1000000, "partitions": self.parts}]},
            self.device, self.devnum, self.sequence,
        )
        self.info = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(179, 33),
                                    st_dev=os.makedev(8, 9))
        self.os = SimpleNamespace(uname=Mock(return_value=SimpleNamespace(machine="aarch64")),
                                  fstat=Mock(return_value=self.info), major=os.major, minor=os.minor,
                                  O_PATH=self.o_path, O_ACCMODE=3, O_RDONLY=0)
        self.sys = SimpleNamespace(platform="linux")
        self.fcntl = SimpleNamespace(F_GETFL=3, fcntl=Mock(return_value=0), ioctl=Mock())
        self.ioctls = []
        self.replies = [self.sequence, self.sectors * 512, self.sequence]
        self.fcntl.ioctl.side_effect = self._ioctl
        for name in ("os", "sys", "fcntl"):
            patcher = patch.object(block_fd, name, getattr(self, name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def _ioctl(self, fd, request, buffer, mutate_flag):
        self.assertEqual(fd, self.fd)
        self.assertEqual(type(buffer), bytearray)
        self.assertEqual(buffer, bytearray(8))
        self.assertIs(mutate_flag, True)
        self.ioctls.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, OSError):
            raise reply
        buffer[:] = reply.to_bytes(8, sys.byteorder)
        return 0

    def validate(self):
        return block_fd.validate_block_fd(self.selection, self.fd)

    def test_reads_exact_ioctls_and_returns_evidence(self):
        self.fcntl.fcntl.return_value = os.O_NONBLOCK
        self.assertEqual(self.validate(), block_fd.BlockFDEvidence(
            self.device, self.devnum, self.sequence, self.sectors * 512,
        ))
        self.os.fstat.assert_called_once_with(self.fd)
        self.fcntl.fcntl.assert_called_once_with(self.fd, self.fcntl.F_GETFL)
        self.assertEqual(self.ioctls, [self.get_diskseq, self.get_size64, self.get_diskseq])

    def test_x86_64_uses_unsigned_64_bit_partition_size(self):
        self.os.uname.return_value.machine = "x86_64"
        self.part["sectors"] = 2**25
        self.selection.observation["parents"][0]["sectors"] = 2**26
        self.replies[1] = 2**34
        self.assertEqual(self.validate().size_bytes, 2**34)

    def test_binds_usb_partition_selected_from_one_media_snapshot(self):
        fixture = observation.BootObservation()
        fixture.setUp()
        handoff, board = fixture.fixture("unit2")
        parents = board.pop("parents")
        with (patch("x96_linux_boot.collect_board", return_value=board),
              patch("x96_linux_boot.collect_parent_snapshot",
                    return_value=(parents, {"/dev/sdb1": self.sequence, "/dev/sdb2": 88})) as collect,
              patch("x96_linux_boot.check_runtime_dt", return_value={})):
            selected = select_linux_boot_fixture(fixture.fleet, handoff, sys_root=Path("saved/sys"),
                                                 proc_root=Path("saved/proc"), probe_partition=object())
            self.info.st_rdev = os.makedev(8, 17)
            evidence = block_fd.validate_block_fd(selected, self.fd)
            self.assertEqual(evidence, block_fd.BlockFDEvidence(
                "/dev/sdb1", "8:17", self.sequence, 262144 * 512,
            ))
            collect.assert_called_once()

    def test_real_ordinary_file_is_rejected_before_flags_or_ioctls(self):
        self.os.fstat.side_effect = os.fstat
        with tempfile.TemporaryFile("w+b") as file:
            with self.assertRaisesRegex(ValueError, "not a block device"):
                block_fd.validate_block_fd(self.selection, file.fileno())
            self.assertFalse(file.closed)
            self.assertTrue(stat.S_ISREG(os.fstat(file.fileno()).st_mode))
        self.fcntl.fcntl.assert_not_called()
        self.fcntl.ioctl.assert_not_called()

    def test_matching_st_dev_does_not_substitute_for_st_rdev(self):
        self.info.st_dev, self.info.st_rdev = self.info.st_rdev, self.info.st_dev
        with self.assertRaisesRegex(ValueError, "device number differs"):
            self.validate()
        self.fcntl.fcntl.assert_not_called()
        self.fcntl.ioctl.assert_not_called()

    def test_non_read_only_and_path_descriptors_stop_before_ioctls(self):
        for flags in (1, 2, 3, self.o_path):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, "reading only"):
                self.fcntl.fcntl.return_value = flags
                self.validate()
        self.fcntl.ioctl.assert_not_called()

    def test_invalid_or_uninspectable_fds_stop_before_ioctls(self):
        for fd in (True, -1, "21"):
            with self.subTest(fd=fd), self.assertRaisesRegex(ValueError, "integer FD"):
                block_fd.validate_block_fd(self.selection, fd)
        self.os.fstat.assert_not_called()
        exc = OSError(errno.EBADF, "closed descriptor")
        self.os.fstat.side_effect = exc
        with self.assertRaisesRegex(ValueError, "cannot inspect FD") as raised:
            self.validate()
        self.assertIs(raised.exception.__cause__, exc)
        self.os.fstat.side_effect = None
        self.fcntl.fcntl.side_effect = exc
        with self.assertRaisesRegex(ValueError, "cannot inspect FD"):
            self.validate()
        self.fcntl.ioctl.assert_not_called()

    def test_stale_or_missing_diskseq_stops_before_size_ioctl(self):
        for sequence in (0, self.sequence + 1):
            with self.subTest(sequence=sequence), self.assertRaisesRegex(ValueError, "disk sequence differs"):
                self.ioctls.clear()
                self.replies = [sequence]
                self.validate()
            self.assertEqual(self.ioctls, [self.get_diskseq])

    def test_sequence_is_rechecked_after_measuring_size(self):
        self.replies[2] = self.sequence + 1
        with self.assertRaisesRegex(ValueError, "disk sequence changed"):
            self.validate()
        self.assertEqual(self.ioctls, [self.get_diskseq, self.get_size64, self.get_diskseq])

    def test_disk_size_is_not_partition_size(self):
        self.replies[1] = 1000000 * 512
        with self.assertRaisesRegex(ValueError, "byte size differs from the selected partition"):
            self.validate()

    def test_unsupported_ioctl_stops_without_fallback(self):
        for index, name in enumerate(("BLKGETDISKSEQ", "BLKGETSIZE64", "BLKGETDISKSEQ")):
            exc = OSError(errno.ENOTTY, "not supported")
            self.replies = [self.sequence, self.sectors * 512, self.sequence]
            self.replies[index] = exc
            self.ioctls.clear()
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, f"{name} failed") as raised:
                self.validate()
            self.assertIs(raised.exception.__cause__, exc)
            self.assertEqual(len(self.ioctls), index + 1)

    def test_unexpected_ioctl_return_status_is_rejected(self):
        self.fcntl.ioctl.side_effect = None
        self.fcntl.ioctl.return_value = 1
        with self.assertRaisesRegex(ValueError, "BLKGETDISKSEQ returned an unexpected status"):
            self.validate()

    def test_selection_requires_unique_exact_observed_pair(self):
        baseline = self.parts[:]
        for parts in ([dict(self.part, devnum="179:99")], [dict(self.part, device="/dev/mmcblk9p9")],
                      [], [self.part, self.part], [self.part, dict(self.part, device="/dev/mmcblk9p9")],
                      [self.part, dict(self.part, devnum="179:99")]):
            with self.subTest(parts=parts), self.assertRaisesRegex(ValueError, "one observed partition"):
                self.parts[:] = parts
                self.validate()
        self.parts[:] = baseline
        self.os.fstat.assert_not_called()

    def test_malformed_selection_or_out_of_range_numbers_are_rejected(self):
        for sectors in (None, True, 0, -1, 2**55):
            with self.subTest(sectors=sectors), self.assertRaisesRegex(ValueError, "invalid selection partition sectors"):
                self.part["sectors"] = sectors
                self.validate()
        self.part["sectors"] = self.sectors
        for sequence in (None, True, 0, -1, 2**64):
            with self.subTest(sequence=sequence), self.assertRaisesRegex(ValueError, "invalid selection disk sequence"):
                block_fd.validate_block_fd(replace(self.selection, disk_sequence=sequence), self.fd)
        for observed in (None, {"parents": [{}]}, {"parents": [{"partitions": [None]}]}):
            with self.subTest(observed=observed), self.assertRaisesRegex(ValueError, "invalid selection"):
                block_fd.validate_block_fd(replace(self.selection, observation=observed), self.fd)
        self.os.fstat.assert_not_called()

    def test_unverified_platforms_do_not_inspect_fd(self):
        with patch.object(self.sys, "platform", "darwin"):
            with self.assertRaisesRegex(ValueError, "Linux arm64/amd64 LP64"):
                self.validate()
        self.os.uname.assert_not_called()
        self.os.uname.return_value.machine = "ppc64le"
        with self.assertRaisesRegex(ValueError, "Linux arm64/amd64 LP64"):
            self.validate()
        self.os.uname.return_value.machine = "x86_64"
        with patch.object(block_fd.struct, "calcsize", return_value=4) as calcsize:
            with self.assertRaisesRegex(ValueError, "Linux arm64/amd64 LP64"):
                self.validate()
            self.assertEqual(calcsize.mock_calls, [call("@N")])
        del self.os.O_PATH
        with self.assertRaisesRegex(ValueError, "Linux arm64/amd64 LP64"):
            self.validate()
        self.os.fstat.assert_not_called()
        self.fcntl.ioctl.assert_not_called()


if __name__ == "__main__":
    unittest.main()

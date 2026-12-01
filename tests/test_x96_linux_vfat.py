import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from x96_block_fd import BlockFDEvidence
from x96_linux_vfat import sample_fd_bound_vfat


class LiveVFATTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name).resolve()
        self.directory = os.open(self.target, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.directory)
        dev = os.fstat(self.directory).st_dev
        self.devnum = f"{os.major(dev)}:{os.minor(dev)}"
        self.held = 111
        self.selection = object()
        self.block = BlockFDEvidence("/dev/sda1", self.devnum, 16, 128 * 1024**2)
        self.source = f"/proc/self/fd/{self.held}"
        self.namespace = (4, 12)
        self.fdinfo = "pos:\t0\nmnt_id:\t22\n"
        self.native_id = self.enterContext(patch("x96_linux_vfat.get_native_id", return_value=os.getpid()))
        self.magic = self.enterContext(patch("x96_linux_vfat.linux_fs_magic", return_value=0x4D44))
        self.validate = self.enterContext(patch("x96_linux_vfat.validate_block_fd", return_value=self.block))
        self.sample = self.enterContext(patch("x96_linux_vfat.sample_linux_mounts"))

    def record(self, *, source=None, target=None, optional="", devnum=None):
        return (f"22 1 {devnum or self.devnum} / {target or self.target} ro,nosuid,nodev,noexec{optional} "
                f"- vfat {source or self.source} ro\n")

    def invoke(self, *, target=None):
        return sample_fd_bound_vfat(self.selection, self.held, self.directory, target=str(target or self.target))

    def test_binds_both_samples_and_keeps_caller_directory_open(self):
        raw = self.record()
        self.sample.side_effect = [(raw, (self.fdinfo,), self.namespace),
                                   (raw, (self.fdinfo, self.fdinfo), self.namespace)]
        witness = self.invoke()
        self.assertEqual((witness.namespace, witness.block), (self.namespace, self.block))
        self.assertEqual(witness.mount.row.source, self.source)
        self.assertEqual([item.args for item in self.validate.call_args_list],
                         [(self.selection, self.held)] * 2)
        first, second = (item.args for item in self.sample.call_args_list)
        self.assertEqual(first, (self.directory,))
        self.assertEqual(second[0], self.directory)
        self.assertNotEqual(second[1], self.directory)
        self.assertTrue(os.fstat(self.directory).st_ino)

    def test_source_alias_wrong_fd_wrong_device_shared_or_writable_rejected_before_reopen(self):
        invalid = (self.record(source="/dev/sda1"), self.record(source="/proc/self/fd/112"),
                   self.record(source="/proc/thread-self/fd/111"), self.record(devnum="253:255"),
                   self.record(optional=" shared:14"), self.record().replace(" / ", " /subdir "),
                   self.record().replace(" ro\n", " rw\n"))
        for raw in invalid:
            with self.subTest(raw=raw), patch("x96_linux_vfat.open_mount_target") as reopen:
                self.sample.return_value = (raw, (self.fdinfo,), self.namespace)
                with self.assertRaises(ValueError):
                    self.invoke()
                reopen.assert_not_called()

    def test_report_and_block_agree_but_held_directory_device_differs(self):
        other = "253:255" if self.devnum != "253:255" else "253:254"
        self.validate.return_value = BlockFDEvidence("/dev/sda1", other, 16, self.block.size_bytes)
        self.sample.return_value = (self.record(devnum=other), (self.fdinfo,), self.namespace)
        with patch("x96_linux_vfat.open_mount_target") as reopen:
            with self.assertRaisesRegex(ValueError, "wrong device"):
                self.invoke()
            reopen.assert_not_called()

    def test_rejected_block_fd_prevents_mount_sampling(self):
        self.validate.side_effect = ValueError("block FD rejected")
        with self.assertRaisesRegex(ValueError, "block FD rejected"):
            self.invoke()
        self.sample.assert_not_called()

    def test_autofs_ancestor_rejected_before_reopen(self):
        raw = f"24 1 0:18 / {self.target.parent} rw - autofs systemd-1 rw\n" + self.record()
        self.sample.return_value = (raw, (self.fdinfo,), self.namespace)
        with patch("x96_linux_vfat.open_mount_target") as reopen:
            with self.assertRaisesRegex(ValueError, "autofs"):
                self.invoke()
            reopen.assert_not_called()

    def test_same_vfat_subdirectory_cannot_stand_in_for_mount_root(self):
        child = self.target / "not-root"
        child.mkdir()
        self.sample.return_value = (self.record(target=child), (self.fdinfo,), self.namespace)
        with self.assertRaisesRegex(ValueError, "not the mount target"):
            self.invoke(target=child)

    def test_namespace_reopened_fd_mount_id_and_changed_mount_are_rejected(self):
        raw = self.record()
        other = self.fdinfo.replace("22", "23")
        cases = ((raw, (self.fdinfo, other), self.namespace),
                 (raw, (self.fdinfo, self.fdinfo), (4, 13)),
                 (raw.replace("22 1", "23 1"), (other, other), self.namespace))
        for sample in cases:
            with self.subTest(sample=sample):
                self.sample.side_effect = [(raw, (self.fdinfo,), self.namespace), sample]
                with self.assertRaisesRegex(ValueError, "namespace or mount ID|changed"):
                    self.invoke()

    def test_revalidates_block_fd_and_rejects_a_changed_witness(self):
        raw = self.record()
        self.sample.side_effect = [(raw, (self.fdinfo,), self.namespace),
                                   (raw, (self.fdinfo, self.fdinfo), self.namespace)]
        self.validate.side_effect = [self.block, BlockFDEvidence("/dev/sda1", self.devnum, 17, self.block.size_bytes)]
        with self.assertRaisesRegex(ValueError, "block FD evidence changed"):
            self.invoke()

    def test_non_leader_rejected_before_sampling_or_using_block_fd(self):
        self.native_id.return_value = os.getpid() + 1
        with self.assertRaisesRegex(ValueError, "thread-group leader"):
            self.invoke()
        self.validate.assert_not_called()
        self.sample.assert_not_called()

    def test_non_vfat_fd_rejected_before_sampling(self):
        self.magic.return_value = 0xEF53
        with self.assertRaisesRegex(ValueError, "readable VFAT"):
            self.invoke()
        self.sample.assert_not_called()

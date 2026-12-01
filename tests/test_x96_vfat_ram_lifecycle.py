from contextlib import contextmanager, nullcontext
import errno
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from x96_block_fd import BlockFDEvidence
from x96_linux_mount_fixture import mounted_vfat_fixture
from x96_linux_vfat import LiveVFATMountEvidence
from x96_live_boot_fixture import prepare_live_boot_fixture
from x96_mount_evidence import MountEvidence, parse_mountinfo


class MountLifecycleTests(unittest.TestCase):
    module = "x96_linux_mount_fixture"
    target = "/tmp/vfat"
    namespace = (5, 10)
    outside = (5, 9)
    block = BlockFDEvidence("/dev/sda1", "8:1", 22, 128 * 1024**2)
    root = "10 1 0:1 / / rw - rootfs rootfs rw\n"
    row = parse_mountinfo("11 10 8:1 / /tmp/vfat ro,nosuid,nodev,noexec - vfat /proc/self/fd/7 ro\n")[0]

    def fake(self, name, **kwargs):
        return self.enterContext(patch(f"{self.module}.{name}", **kwargs))

    def setUp(self):
        self.fake("get_native_id", return_value=os.getpid())
        self.fake("validate_block_fd", return_value=self.block)
        self.before = self.fake("sample_linux_mounts", return_value=(self.root, (), self.namespace))
        self.fake("open_mount_target", return_value=nullcontext(8))
        self.slot = self.fake("_empty_slot", return_value=(4, 5, 10))
        self.fake("mount_source_for_block_fd", return_value=nullcontext(self.row.source))
        self.mount = self.fake("_mount_fat")
        self.unmount = self.fake("_unmount")
        self.rows = self.fake("_rows", side_effect=[(self.row,), parse_mountinfo(self.root)])
        witness = LiveVFATMountEvidence(MountEvidence(self.row, 22), self.namespace, self.block)
        self.witness = self.fake("sample_fd_bound_vfat", return_value=witness)

    def mount_scope(self, *, outside=None):
        return mounted_vfat_fixture(object(), 7, target=self.target, outside_namespace=outside or self.outside)

    def test_mount_and_normal_unmount(self):
        with self.mount_scope() as fd:
            self.assertEqual(fd, 8)
            self.unmount.assert_not_called()
        self.mount.assert_called_once_with(self.row.source, self.target)
        self.unmount.assert_called_once_with(self.target)
        self.assertEqual(self.slot.call_count, 2)

    def test_no_isolation_or_already_mounted_target_rejected_before_mount(self):
        with self.assertRaisesRegex(ValueError, "isolated"):
            with self.mount_scope(outside=self.namespace):
                self.fail("entered the mount")
        self.before.return_value = (self.root + "11 10 0:12 / /tmp/vfat rw - tmpfs tmpfs rw\n", (), self.namespace)
        with self.assertRaisesRegex(ValueError, "already mounted"):
            with self.mount_scope():
                self.fail("entered an existing mount")
        self.mount.assert_not_called()
        self.unmount.assert_not_called()

    def test_no_initial_witness_or_replacement_never_unmounted(self):
        self.witness.side_effect = ValueError("initial witness failed")
        with self.assertRaisesRegex(ValueError, "cannot identify own mount"):
            with self.mount_scope():
                self.fail("yielded an unwitnessed mount")
        self.unmount.assert_not_called()
        self.witness.side_effect = None
        self.rows.side_effect = [(parse_mountinfo(
            "12 10 8:1 / /tmp/vfat ro,nosuid,nodev,noexec - vfat /proc/self/fd/7 ro\n")[0],)]
        with self.assertRaisesRegex(ValueError, "cannot identify own mount"):
            with self.mount_scope():
                pass
        self.unmount.assert_not_called()

    def test_underlying_mount_id_changed_rejected_after_normal_unmount(self):
        self.slot.side_effect = [(4, 5, 10), (4, 5, 15)]
        with self.assertRaisesRegex(ValueError, "underlying target changed"):
            with self.mount_scope():
                pass
        self.unmount.assert_called_once_with(self.target)


class BootFixtureOrderTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.fail_unmount = False
        self.add = lambda label, result: lambda *args, **kw: self.calls.append(label) or result
        for name, action in (
            ("check_handoff", self.add("handoff", {})),
            ("check_boot_selection", self.add("selection", {})),
            ("verify_ram_stage_fd", self.add("ram-proof", (1, 2))),
            ("mounted_vfat_fixture", self.scope),
            ("compile_pinned_runtime_files", self.add("compile", {})),
            ("stage_runtime_ram_fixture", self.add("marker", {"boot_authorized": False})),
        ):
            self.enterContext(patch(f"x96_live_boot_fixture.{name}", side_effect=action))

    @contextmanager
    def scope(self, *args, **kwargs):
        self.calls.append("mount")
        yield 3
        self.calls.append("unmount")
        if self.fail_unmount:
            raise OSError(errno.EBUSY, "fixture mount is busy")

    def invoke(self):
        return prepare_live_boot_fixture({}, "unit3", "lab", "os", "pin", "cmdline", object(),
                                         block_fd=8, media_target="/tmp/vfat", outside_namespace=(1, 2),
                                         ram_fd=9, ram_target="/tmp/ram", approved_network={}, openssl_path="openssl")

    def test_marker_written_only_after_successful_normal_unmount(self):
        self.assertFalse(self.invoke()["boot_authorized"])
        self.assertEqual(self.calls, ["handoff", "selection", "ram-proof", "mount", "compile",
                                      "unmount", "ram-proof", "marker"])

    def test_failed_unmount_prevents_all_staging(self):
        self.fail_unmount = True
        with self.assertRaisesRegex(OSError, "busy"):
            self.invoke()
        self.assertEqual(self.calls[-1], "unmount")
        self.assertNotIn("marker", self.calls)

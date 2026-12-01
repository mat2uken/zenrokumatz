"""Mount-contract fixtures and a Linux read-only sanity check."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_linux_mount_sample import linux_fs_magic
from x96_ram_evidence import TMPFS_MAGIC, verify_ram_stage_fd, check_ram_mount
from x96_runtime_stage import CAPS, MARKER, STAGE, stage_runtime_ram_fixture


def report(target, devnum):
    return f"100 1 {devnum} / {target} rw,nosuid,nodev,noexec - tmpfs ram rw,noswap,size=1024k\n"


def fdinfo(mount_id=100):
    return f"pos:\t0\nflags:\t02000000\nmnt_id:\t{mount_id}\n"


class RamStageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="x96-ram-")
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.target = str(self.directory)
        self.fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)
        self.devnum = f"{os.major(self.directory.stat().st_dev)}:{os.minor(self.directory.stat().st_dev)}"
        self.fixture = {name: b"fictional" for name in CAPS}

    def sample(self, *fds, namespace=(5, 22)):
        return report(self.target, self.devnum), tuple(fdinfo() for _ in fds), namespace

    def verify(self):
        return verify_ram_stage_fd(self.fd, target=self.target)

    def test_mountinfo_must_match_the_target_and_both_fds(self):
        raw = report(self.target, self.devnum)
        row = check_ram_mount(raw, fdinfo(), fdinfo(), target=self.target, devnum=self.devnum)
        self.assertEqual(row.mount_id, 100)
        for fake in (raw.replace("/ " + self.target, "/sub " + self.target),
                     raw.replace(" - tmpfs", " - overlay"), raw.replace("noswap,", ""),
                     raw.replace("rw,nosuid", "ro,nosuid"), raw.replace(",nodev", ""),
                     raw.replace(",noexec", ""), raw.replace(",nosuid", ""),
                     raw.replace(" - tmpfs", " shared:2 - tmpfs"),
                     raw + raw.replace("100 1", "101 1").replace(self.target, self.target + "/child"),
                     raw + raw.replace("100 1", "101 1").replace(self.target, self.target + "-alias"),
                     raw + raw.replace("100 1", "101 1")):
            with self.subTest(sample=fake), self.assertRaises(ValueError):
                check_ram_mount(fake, fdinfo(), fdinfo(), target=self.target, devnum=self.devnum)
        for old, new in ((99, 100), (100, 99)):
            with self.assertRaisesRegex(ValueError, "opened tmpfs mount root"):
                check_ram_mount(raw, fdinfo(old), fdinfo(new), target=self.target, devnum=self.devnum)

    def test_fd_kind_read_permission_identity_and_shared_mode(self):
        with patch("x96_ram_evidence.linux_fs_magic", return_value=0xEF53):
            with self.assertRaisesRegex(ValueError, "not tmpfs"):
                self.verify()
        with (patch("x96_ram_evidence.linux_fs_magic", return_value=TMPFS_MAGIC),
              patch("x96_ram_evidence.sample_linux_mounts", side_effect=self.sample) as sample):
            self.directory.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "mode 0700"):
                self.verify()
            self.directory.chmod(0o700)
            sample.assert_not_called()
            good = self.verify()
            self.assertEqual(good.namespace, (5, 22))
            self.assertEqual(good.directory[1], self.directory.stat().st_ino)

    def test_rejects_reported_autofs_before_looking_up_the_target(self):
        raw = report(self.target, self.devnum)
        parent = str(self.directory.parent)
        raw += f"199 1 0:22 / {parent} rw - autofs automount rw\n"
        with (patch("x96_ram_evidence.linux_fs_magic", return_value=TMPFS_MAGIC),
              patch("x96_ram_evidence.sample_linux_mounts", return_value=(raw, (fdinfo(),), (5, 22))),
              patch("x96_ram_evidence.open_mount_target") as opened):
            with self.assertRaisesRegex(ValueError, "autofs"):
                self.verify()
        opened.assert_not_called()

    def test_rejects_namespace_changes_during_target_reopening(self):
        with (patch("x96_ram_evidence.linux_fs_magic", return_value=TMPFS_MAGIC),
              patch("x96_ram_evidence.sample_linux_mounts", side_effect=[
                  self.sample(1), self.sample(1, 2, namespace=(5, 23))])):
            with self.assertRaisesRegex(ValueError, "mount changed while checking"):
                self.verify()

    def test_stage_stops_on_ram_mismatch_before_writes(self):
        with patch("x96_ram_evidence.linux_fs_magic", return_value=0xEF53):
            with self.assertRaisesRegex(ValueError, "not tmpfs"):
                stage_runtime_ram_fixture(self.fd, self.fixture, mount_target=self.target)
        self.assertFalse((self.directory / STAGE).exists())

    def test_stage_has_no_marker_if_namespace_changes_between_checks(self):
        with (patch("x96_ram_evidence.linux_fs_magic", return_value=TMPFS_MAGIC),
              patch("x96_ram_evidence.sample_linux_mounts", side_effect=[
                  self.sample(1), self.sample(1, 2),
                  self.sample(1, namespace=(5, 23)), self.sample(1, 2, namespace=(5, 23))])):
            with self.assertRaisesRegex(ValueError, "destination evidence changed"):
                stage_runtime_ram_fixture(self.fd, self.fixture, mount_target=self.target)
        self.assertFalse((self.directory / STAGE / MARKER).exists())

    def test_stage_with_stable_ram_fixture_is_not_boot_permission(self):
        with (patch("x96_ram_evidence.linux_fs_magic", return_value=TMPFS_MAGIC),
              patch("x96_ram_evidence.sample_linux_mounts", side_effect=self.sample) as sample):
            result = stage_runtime_ram_fixture(self.fd, self.fixture, mount_target=self.target)
        self.assertEqual(sample.call_count, 4)
        self.assertTrue((self.directory / STAGE / MARKER).is_dir())
        self.assertFalse(result["boot_authorized"])
        self.assertFalse(result["service_start_authorized"])

    @unittest.skipUnless(sys.platform == "linux" and os.environ.get("X96_DOCKER_RAM_TEST") == "1",
                         "requires the isolated Docker test tmpfs")
    def test_real_dedicated_swap_allowed_tmpfs_is_rejected(self):
        path = "/run/x96-test-backed"
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.assertEqual(linux_fs_magic(fd), TMPFS_MAGIC)
            with self.assertRaisesRegex(ValueError, "with noswap"):
                verify_ram_stage_fd(fd, target=path)
        finally:
            os.close(fd)

    @unittest.skipUnless(sys.platform == "linux" and Path("/dev/shm").is_dir(), "requires Linux /dev/shm")
    def test_real_tmpfs_subdir_is_not_the_mount_root(self):
        with tempfile.TemporaryDirectory(prefix="x96-ram-test-", dir="/dev/shm") as path:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaisesRegex(ValueError, "mount target"):
                    verify_ram_stage_fd(fd, target=path)
            finally:
                os.close(fd)


if __name__ == "__main__":
    unittest.main()

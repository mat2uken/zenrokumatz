from contextlib import nullcontext
import ctypes
import errno
import os
from pathlib import Path
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import x96_linux_mount_sample as sample
from x96_mount_evidence import MAX_FDINFO, MAX_MOUNTINFO, parse_fd_mount_id


class ABITests(unittest.TestCase):
    def test_rejects_non_linux_wrong_machine_or_wrong_word_size_before_libc(self):
        for platform, arch, word_size in (("darwin", "arm64", 8), ("linux", "armv7l", 8),
                                           ("linux", "x86_64", 4)):
            with (self.subTest(platform=platform, arch=arch, word_size=word_size),
                  patch.object(sample, "sys", SimpleNamespace(platform=platform)),
                  patch.object(sample.os, "uname", return_value=SimpleNamespace(machine=arch)),
                  patch.object(sample.ctypes, "sizeof", return_value=word_size),
                  patch.object(sample.ctypes, "CDLL") as libc):
                for invoke in (lambda: sample.linux_fs_magic(0), sample.sample_linux_mounts):
                    with self.assertRaises(OSError) as exc:
                        invoke()
                    self.assertEqual(exc.exception.errno, errno.ENOTSUP)
                libc.assert_not_called()

    @patch.object(sample, "_require_linux_abi")
    def test_fstatfs_uses_aligned_native_buffer_and_only_first_word(self, _abi):
        def fstatfs(fd, storage):
            self.assertEqual(fd, 17)
            self.assertEqual(ctypes.addressof(storage) % ctypes.alignment(ctypes.c_long), 0)
            self.assertGreater(ctypes.sizeof(storage), 120)
            storage[0] = 0x9FA0
            storage[1] = -1
            return 0

        function = Mock(side_effect=fstatfs)
        with patch.object(sample.ctypes, "CDLL", return_value=SimpleNamespace(fstatfs=function)) as libc:
            self.assertEqual(sample.linux_fs_magic(17), 0x9FA0)
        libc.assert_called_once_with(None, use_errno=True)
        self.assertEqual(function.argtypes, (ctypes.c_int, ctypes.POINTER(ctypes.c_long)))
        self.assertIs(function.restype, ctypes.c_int)

    @patch.object(sample, "_require_linux_abi")
    def test_fstatfs_fails_closed_on_libc_error_or_invalid_fd(self, _abi):
        function = Mock(return_value=-1)
        with (patch.object(sample, "_libc_function", return_value=function) as libc,
              patch.object(sample.ctypes, "get_errno", return_value=errno.EBADF)):
            for invalid in (-1, 2**32, True, "17"):
                with self.subTest(invalid=invalid), self.assertRaises(OSError) as exc:
                    sample.linux_fs_magic(invalid)
                self.assertEqual(exc.exception.errno, errno.EBADF)
            libc.assert_not_called()
            with self.assertRaises(OSError) as exc:
                sample.linux_fs_magic(17)
            self.assertEqual(exc.exception.errno, errno.EBADF)

    def test_openat2_uses_no_cross_mount_or_symlinks_and_does_not_fallback(self):
        def syscall(number, parent, name, how_ptr, size):
            self.assertEqual((number, parent.value, name.value, size.value), (437, 19, b"mountinfo", 24))
            how = ctypes.cast(how_ptr, ctypes.POINTER(sample._OpenHow)).contents
            self.assertEqual((how.flags, how.mode, how.resolve),
                             (os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY, 0, 0x05))
            return -1

        for denied in (errno.ENOSYS, errno.EPERM, errno.EXDEV, errno.ELOOP):
            with (self.subTest(denied=denied), patch.object(sample, "_libc_function", return_value=syscall),
                  patch.object(sample.ctypes, "get_errno", return_value=denied),
                  patch.object(sample.os, "open") as ordinary_open, self.assertRaises(OSError) as exc):
                sample._open_proc("mountinfo", os.O_RDONLY, dir_fd=19)
            self.assertEqual(exc.exception.errno, denied)
            ordinary_open.assert_not_called()


class ReportTests(unittest.TestCase):
    def read_payload(self, data, limit, **opts):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report"
            report.write_bytes(data)
            with patch.object(sample, "_open_proc", return_value=os.open(report, os.O_RDONLY)) as opened:
                try:
                    return sample._read_report("test", limit, dir_fd=17, **opts)
                finally:
                    with self.assertRaises(OSError) as exc:
                        os.fstat(opened.return_value)
                    self.assertEqual(exc.exception.errno, errno.EBADF)

    def test_byte_bounds_and_complete_utf8_reports(self):
        for limit in (MAX_FDINFO, MAX_MOUNTINFO):
            data = b"x" * (limit - 1) + b"\n"
            self.assertEqual(len(self.read_payload(data, limit)), limit)
            for oversized in (data + b"\n", "世".encode() * (limit // 3 + 1) + b"\n"):
                with self.subTest(limit=limit), self.assertRaises(OSError) as exc:
                    self.read_payload(oversized, limit)
                self.assertEqual(exc.exception.errno, errno.EFBIG)
        for malformed in (b"", b"partial", b"nul\x00\n", b"del\x7f\n", b"cr\r\n", b"\xff\n", b"tab\t\n"):
            with self.subTest(malformed=malformed), self.assertRaises(OSError) as exc:
                self.read_payload(malformed, MAX_FDINFO)
            self.assertEqual(exc.exception.errno, errno.EIO)
        self.assertEqual(self.read_payload(b"mnt_id:\t13\n", MAX_FDINFO, tabs=True), "mnt_id:\t13\n")


class ProcIdentityTests(unittest.TestCase):
    def setUp(self):
        patches = {
            "abi": patch.object(sample, "_require_linux_abi"),
            "opath": patch.object(sample.os, "O_PATH", 0o10000000, create=True),
            "pid": patch.object(sample.os, "getpid", return_value=310),
            "tid": patch.object(sample, "get_native_id", return_value=310),
            "stat": patch.object(sample.os, "fstat"),
            "close": patch.object(sample.os, "close"),
            "open_root": patch.object(sample.os, "open", return_value=21),
            "magic": patch.object(sample, "linux_fs_magic", return_value=0x9FA0),
            "link": patch.object(sample, "_proc_link", return_value="310"),
            "open_proc": patch.object(sample, "_open_proc", side_effect=[22, 23, 24]),
            "namespace": patch.object(sample, "_mount_namespace", side_effect=lambda _: nullcontext((10, 12))),
            "read": patch.object(sample, "_read_report"),
        }
        for name, mock_patch in patches.items():
            setattr(self, name, mock_patch.start())
            self.addCleanup(mock_patch.stop)

    def test_uses_ordered_caller_fd_names_and_rechecks_mountinfo(self):
        self.read.side_effect = ["mounts", "one", "two", "mounts"]
        self.assertEqual(sample.sample_linux_mounts(7, 5), ("mounts", ("one", "two"), (10, 12)))
        self.open_root.assert_called_once_with("/proc", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
        self.link.assert_called_once_with("self", dir_fd=21)
        flags = os.O_PATH | os.O_DIRECTORY
        self.assertEqual(self.open_proc.call_args_list,
                         [call("310", flags, dir_fd=21), call("ns", flags, dir_fd=22),
                          call("fdinfo", flags, dir_fd=22)])
        self.assertEqual(self.read.call_args_list,
                         [call("mountinfo", MAX_MOUNTINFO, dir_fd=22), call("7", MAX_FDINFO, dir_fd=24, tabs=True),
                          call("5", MAX_FDINFO, dir_fd=24, tabs=True), call("mountinfo", MAX_MOUNTINFO, dir_fd=22)])
        self.assertEqual(self.namespace.call_args_list, [call(23), call(23)])
        self.assertEqual(self.close.call_args_list, [call(24), call(23), call(22), call(21)])

    def test_invalid_fd_cannot_be_recycled_by_an_internal_open(self):
        self.stat.side_effect = OSError(errno.EBADF, "closed caller FD")
        with self.assertRaises(OSError) as exc:
            sample.sample_linux_mounts(21)
        self.assertEqual(exc.exception.errno, errno.EBADF)
        self.open_root.assert_not_called()

    def test_untrusted_proc_does_not_access_any_children(self):
        self.magic.return_value = 0xEF53
        with self.assertRaisesRegex(OSError, "procfs"):
            sample.sample_linux_mounts()
        self.link.assert_not_called()
        self.open_proc.assert_not_called()
        self.close.assert_called_once_with(21)

    def test_wrong_or_malformed_proc_self_is_never_followed(self):
        for bad in ("311", "0310", "/310", "310/../310", "310\n", "３１０"):
            self.link.return_value = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(OSError, "current PID"):
                sample.sample_linux_mounts()
        self.open_proc.assert_not_called()

    def test_changed_mount_table_is_rejected(self):
        self.read.side_effect = ["before", "after"]
        with self.assertRaisesRegex(OSError, "mountinfo changed"):
            sample.sample_linux_mounts()

    def test_changed_namespace_is_rejected(self):
        self.read.return_value = "mounts"
        self.namespace.side_effect = [nullcontext((10, 12)), nullcontext((10, 13))]
        with self.assertRaisesRegex(OSError, "namespace changed"):
            sample.sample_linux_mounts()


class NamespaceLinkTests(unittest.TestCase):
    def test_wrong_namespace_link_is_not_followed(self):
        with (patch.object(sample, "_proc_link", return_value="net:[13]"),
              patch.object(sample.os, "open") as open_namespace):
            with self.assertRaisesRegex(OSError, "magic link"), sample._mount_namespace(8):
                self.fail("accepted a network namespace link")
            open_namespace.assert_not_called()


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine in ("x86_64", "aarch64")
                     and ctypes.sizeof(ctypes.c_void_p) == 8, "requires supported Linux ABI")
class LiveProcTests(unittest.TestCase):
    def test_real_proc_reads_for_temporary_directory_and_regular_file(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile(dir=directory) as file:
            dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            proc_fd = os.open("/proc", os.O_PATH | os.O_DIRECTORY)
            try:
                self.assertEqual(sample.linux_fs_magic(proc_fd), 0x9FA0)
                fds = (file.fileno(), dir_fd)
                expected = tuple(Path(f"/proc/self/fdinfo/{fd}").read_text() for fd in fds)
                self.assertNotEqual(*expected)
                namespace = os.stat("/proc/thread-self/ns/mnt")
                with ThreadPoolExecutor(max_workers=1) as executor:
                    for mountinfo, reports, identity in (sample.sample_linux_mounts(*fds),
                            executor.submit(sample.sample_linux_mounts, *fds).result()):
                        self.assertEqual(reports, expected)
                        self.assertEqual(identity, (namespace.st_dev, namespace.st_ino))
                        ids = {int(line.split(" ", 1)[0]) for line in mountinfo.splitlines()}
                        self.assertTrue(all(parse_fd_mount_id(report) in ids for report in reports))
                self.assertEqual(os.fstat(dir_fd), os.stat(directory))
                self.assertTrue(os.fstat(file.fileno()).st_ino)
            finally:
                os.close(proc_fd)
                os.close(dir_fd)


if __name__ == "__main__":
    unittest.main()

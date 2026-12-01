from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_approval_fixture_ledger import consume_fixture_id


APPROVAL_ID = "a0167250c162433abfac33cc8bc94908"
OTHER_ID = "1998fadffb94456287be46ed36738bd1"


def _marker(approval_id):
    digest = hashlib.sha256(b"x96-approval-fixture-ledger:v1\0" + approval_id.encode("ascii"))
    return "consumed-" + digest.hexdigest()


@contextmanager
def _open_directory(path, flags=os.O_RDONLY):
    fd = os.open(path, flags | os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)


class ApprovalFixtureLedger(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.path.chmod(0o700)

    def test_one_marker_per_id_and_replay_after_reopening(self):
        def observe_sync(held):
            self.assertNotEqual(held, fd)
            self.assertTrue(os.path.samestat(os.fstat(held), os.fstat(fd)))
            self.assertEqual(os.listdir(held), [_marker(APPROVAL_ID)])
            real_fsync(held)

        real_fsync = os.fsync
        with _open_directory(self.path) as fd, patch("os.fsync", side_effect=observe_sync) as sync:
            self.assertIsNone(consume_fixture_id(fd, APPROVAL_ID))
            self.assertTrue(stat.S_ISDIR(os.fstat(fd).st_mode))
            sync.assert_called_once()
        with _open_directory(self.path) as reopened:
            with self.assertRaises(FileExistsError):
                consume_fixture_id(reopened, APPROVAL_ID)
            self.assertIsNone(consume_fixture_id(reopened, OTHER_ID))
        self.assertEqual(sorted(os.listdir(self.path)), sorted(map(_marker, (APPROVAL_ID, OTHER_ID))))

    def test_held_directory_not_replacement_at_original_path(self):
        original = self.path / "original"
        held_path = self.path / "moved"
        original.mkdir()
        original.chmod(0o700)
        with _open_directory(original) as fd:
            original.rename(held_path)
            original.mkdir()
            original.chmod(0o700)
            consume_fixture_id(fd, APPROVAL_ID)
        self.assertEqual(os.listdir(original), [])
        self.assertEqual(os.listdir(held_path), [_marker(APPROVAL_ID)])

    def test_concurrent_calls_have_exactly_one_winner(self):
        count = 8
        start = Barrier(count, timeout=10)

        def attempt():
            with _open_directory(self.path) as fd:
                start.wait()
                try:
                    consume_fixture_id(fd, APPROVAL_ID)
                except FileExistsError:
                    return False
                return True

        with ThreadPoolExecutor(max_workers=count) as workers:
            attempts = [workers.submit(attempt) for _ in range(count)]
            self.assertEqual(sum(attempt.result(timeout=15) for attempt in attempts), 1)
        self.assertEqual(os.listdir(self.path), [_marker(APPROVAL_ID)])

    def test_sync_failure_leaves_the_id_reserved(self):
        with _open_directory(self.path) as fd:
            with patch("os.fsync", side_effect=OSError(errno.EIO, "injected sync failure")) as sync:
                with self.assertRaises(OSError) as failure:
                    consume_fixture_id(fd, APPROVAL_ID)
                self.assertEqual(failure.exception.errno, errno.EIO)
                sync.assert_called_once()
        self.assertEqual(os.listdir(self.path), [_marker(APPROVAL_ID)])
        with _open_directory(self.path) as reopened, patch("os.fsync") as sync:
            with self.assertRaises(FileExistsError):
                consume_fixture_id(reopened, APPROVAL_ID)
            sync.assert_not_called()

    def test_any_existing_entry_blocks_without_replacement(self):
        def incomplete_directory(entry):
            entry.mkdir()
            (entry / "partial").write_text("preserve", encoding="ascii")

        for kind, precreate in (
            ("file", lambda entry: entry.write_text("preserve", encoding="ascii")),
            ("dangling-symlink", lambda entry: entry.symlink_to("missing")),
            ("partial-directory", incomplete_directory),
        ):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(dir=self.path) as path:
                directory = Path(path)
                directory.chmod(0o700)
                entry = directory / _marker(APPROVAL_ID)
                precreate(entry)
                original = entry.lstat()
                with _open_directory(directory) as fd, patch("os.fsync") as sync:
                    with self.assertRaises(FileExistsError):
                        consume_fixture_id(fd, APPROVAL_ID)
                    sync.assert_not_called()
                self.assertTrue(os.path.samestat(entry.lstat(), original))
                self.assertEqual(list(directory.iterdir()), [entry])

    def test_restrictive_umask_does_not_allow_retry_or_create_extra_entries(self):
        with _open_directory(self.path) as fd:
            previous = os.umask(0o200)
            try:
                consume_fixture_id(fd, APPROVAL_ID)
            finally:
                os.umask(previous)
            with self.assertRaises(FileExistsError):
                consume_fixture_id(fd, APPROVAL_ID)
        marker = self.path / _marker(APPROVAL_ID)
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o500)
        self.assertEqual(list(self.path.iterdir()), [marker])

    def test_invalid_ids_are_rejected_without_creating_entries(self):
        invalid_ids = (None, 1, b"abc", "../fixture", "a" * 32, "ab" * 15, "ab" * 33,
                       APPROVAL_ID.upper(), APPROVAL_ID + "\n")
        with _open_directory(self.path) as fd:
            for bad in invalid_ids:
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "approval_id"):
                    consume_fixture_id(fd, bad)
        self.assertEqual(os.listdir(self.path), [])

    def test_invalid_fd_and_inspection_failure_leave_directory_empty(self):
        for invalid in (None, True, -1, str(self.path), self.path):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "directory FD"):
                consume_fixture_id(invalid, APPROVAL_ID)
        with _open_directory(self.path) as fd:
            with patch("os.fstat", side_effect=OSError(errno.EIO, "injected fstat failure")):
                with self.assertRaises(OSError) as failure:
                    consume_fixture_id(fd, APPROVAL_ID)
                self.assertEqual(failure.exception.errno, errno.EIO)
            self.assertTrue(stat.S_ISDIR(os.fstat(fd).st_mode))
        with self.assertRaises(OSError) as failure:
            consume_fixture_id(fd, APPROVAL_ID)
        self.assertEqual(failure.exception.errno, errno.EBADF)
        self.assertEqual(os.listdir(self.path), [])

    def test_parent_must_be_a_directory_owned_by_euid_and_exactly_mode_0700(self):
        for permission in (0o500, 0o710, 0o1700):
            with self.subTest(permission=oct(permission)), _open_directory(self.path) as fd:
                self.path.chmod(permission)
                try:
                    with self.assertRaisesRegex(ValueError, "mode 0700"):
                        consume_fixture_id(fd, APPROVAL_ID)
                finally:
                    self.path.chmod(0o700)
        with _open_directory(self.path) as fd, patch("os.geteuid", return_value=self.path.stat().st_uid + 1):
            with self.assertRaisesRegex(ValueError, "owned by the effective UID"):
                consume_fixture_id(fd, APPROVAL_ID)
        self.assertEqual(os.listdir(self.path), [])
        with tempfile.TemporaryFile(dir=self.path) as regular:
            os.fchmod(regular.fileno(), 0o700)
            with self.assertRaisesRegex(ValueError, "expected a directory"):
                consume_fixture_id(regular.fileno(), APPROVAL_ID)

    def test_nonread_access_mode_is_rejected(self):
        # POSIX directory opens cannot set O_WRONLY or O_RDWR; inject F_GETFL.
        for flags in (os.O_WRONLY, os.O_RDWR):
            with self.subTest(flags=flags), _open_directory(self.path) as fd:
                with patch.object(fcntl, "fcntl", return_value=flags):
                    with self.assertRaisesRegex(ValueError, "ordinary read-only"):
                        consume_fixture_id(fd, APPROVAL_ID)
        self.assertEqual(os.listdir(self.path), [])

    @unittest.skipUnless(hasattr(os, "O_PATH"), "requires Linux O_PATH")
    def test_path_only_directory_fd_is_rejected(self):
        with _open_directory(self.path, os.O_PATH) as fd:
            with self.assertRaisesRegex(ValueError, "ordinary read-only"):
                consume_fixture_id(fd, APPROVAL_ID)
        self.assertEqual(os.listdir(self.path), [])

    @unittest.skipUnless(sys.platform == "darwin" and hasattr(os, "O_SEARCH") and hasattr(os, "O_EVTONLY"),
                         "requires macOS O_SEARCH and O_EVTONLY")
    def test_search_and_event_only_directory_fds_are_rejected(self):
        for flags in (os.O_SEARCH, os.O_EVTONLY):
            with self.subTest(flags=flags), _open_directory(self.path, flags) as fd:
                with self.assertRaisesRegex(ValueError, "ordinary read-only"):
                    consume_fixture_id(fd, APPROVAL_ID)
        self.assertEqual(os.listdir(self.path), [])


if __name__ == "__main__":
    unittest.main()

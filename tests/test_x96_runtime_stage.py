import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_runtime_stage import CAPS, MARKER, STAGE, _create_file, stage_runtime_fixture


class RuntimeStageTests(unittest.TestCase):
    def setUp(self):
        owner = tempfile.TemporaryDirectory()
        self.addCleanup(owner.cleanup)
        self.root = Path(owner.name)
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)
        self.files = {name: b"fixture-secret" for name in CAPS}
        self.stage = self.root / STAGE

    def test_fixed_private_files_are_complete_without_authorizing_services(self):
        result = stage_runtime_fixture(self.fd, self.files)
        self.assertEqual(set(p.name for p in self.stage.iterdir()), set(self.files) | {MARKER})
        self.assertEqual(stat.S_IMODE(self.stage.stat().st_mode), 0o700)
        for name, data in self.files.items():
            with self.subTest(name=name):
                path = self.stage / name
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertTrue((self.stage / MARKER).is_dir())
        self.assertFalse(list((self.stage / MARKER).iterdir()))
        self.assertNotIn("fixture-secret", str(result))
        self.assertFalse(result["boot_authorized"])
        self.assertFalse(result["write_authorized"])
        self.assertFalse(result["service_start_authorized"])
        self.assertTrue(os.fstat(self.fd).st_mode)

    def test_never_overwrites_existing_files_or_follows_stage_symlinks(self):
        other = self.root / "other"
        other.mkdir()
        sentinel = other / "network.json"
        sentinel.write_bytes(b"untouched")
        self.stage.symlink_to(other)
        with self.assertRaises(FileExistsError):
            stage_runtime_fixture(self.fd, self.files)
        self.assertEqual(sentinel.read_bytes(), b"untouched")
        self.stage.unlink()
        stage_runtime_fixture(self.fd, self.files)
        with self.assertRaises(FileExistsError):
            stage_runtime_fixture(self.fd, dict(self.files, **{"network.json": b"wrong"}))
        self.assertEqual((self.stage / "network.json").read_bytes(), self.files["network.json"])

    def test_bad_names_and_sizes_do_not_create_any_stage(self):
        for invalid in (dict(self.files, **{"../key": b"data"}), {},
                        dict(self.files, **{"card.json": b""}),
                        dict(self.files, **{"card.json": b"x" * (CAPS["card.json"] + 1)})):
            with self.subTest(keys=tuple(invalid)), self.assertRaises(ValueError):
                stage_runtime_fixture(self.fd, invalid)
            self.assertFalse(self.stage.exists())

    def test_shared_directory_is_rejected(self):
        self.root.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "mode 0700"):
            stage_runtime_fixture(self.fd, self.files)
        self.assertFalse(self.stage.exists())

    def test_failure_leaves_private_partial_stage_without_completion(self):
        def fail_somewhere(fd, name, value):
            if name == "service.json":
                raise OSError("fixture interruption")
            _create_file(fd, name, value)

        with (patch("x96_runtime_stage._create_file", side_effect=fail_somewhere),
              self.assertRaisesRegex(OSError, "fixture interruption")):
            stage_runtime_fixture(self.fd, self.files)
        self.assertTrue((self.stage / "network.json").is_file())
        self.assertFalse((self.stage / MARKER).exists())
        self.assertEqual(stat.S_IMODE(self.stage.stat().st_mode), 0o700)
        with self.assertRaises(FileExistsError):
            stage_runtime_fixture(self.fd, self.files)


if __name__ == "__main__":
    unittest.main()

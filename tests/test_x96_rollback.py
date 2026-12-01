import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from test_x96_boot_keys import BLOB, FINGERPRINT, OPENSSL
from test_x96_release import valid_image
from x96_fleet import load_fleet
from x96_media_geometry import FAT_BYTES, FAT_OFFSET
from x96_rollback import BASE_FILES, EXT4, MANIFEST, verify_rollback_backup


class RollbackTest(unittest.TestCase):
    def backup(self, uid="unit3"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.fleet = load_fleet()
        self.uid, self.release = uid, "legacy-safe"
        self.unit = self.fleet["units"][uid]
        self.unit["host_key"] = FINGERPRINT
        self.names = dict(BASE_FILES)
        first, _ = valid_image()
        boot = bytearray(first[FAT_OFFSET:])
        struct.pack_into("<I", boot, 67, int(self.unit["media"]["fat_id"].replace("-", ""), 16))
        self.put("boot", boot, size=FAT_BYTES)
        self.env = (f'aml_dt={self.unit["aml_dt"]}\nethaddr={self.unit["mac"]}\n'
                    'bootcmd=run saved_boot\ncustom=opaque-demo-value\n').encode()
        self.put("env", self.env)
        self.put("identity", b"private fictional identity")
        self.put("host_key", BLOB)
        self.geometry = None
        if self.unit["legacy_root"] == "ext4":
            self.geometry = {"start_sectors": 264192, "sectors": 512}
            self.names["root"] = EXT4
            ext = bytearray(2048)
            ext[1080:1082] = b"\x53\xef"
            struct.pack_into("<I", ext, 1028, 64)
            struct.pack_into("<I", ext, 1048, 2)
            self.put("root", ext, size=262144)
        self.document = {"schema": 1, "unit": uid, "old_release": self.release,
                         "legacy_root": self.unit["legacy_root"], "media": self.unit["media"],
                         "root_geometry": self.geometry}
        self.seal()

    def put(self, role, value, size=None):
        path = self.directory / self.names[role]
        with path.open("wb") as out:
            out.write(value)
            if size is not None:
                out.truncate(size)
        path.chmod(0o600)
        return path

    def seal(self):
        self.document["files"] = {}
        for role, name in self.names.items():
            with (self.directory / name).open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            self.document["files"][role] = {"bytes": (self.directory / name).stat().st_size, "sha256": digest}
        raw = json.dumps(self.document).encode()
        path = self.directory / MANIFEST
        path.write_bytes(raw)
        path.chmod(0o600)
        self.pin = hashlib.sha256(raw).hexdigest()

    def verify(self):
        return verify_rollback_backup(self.fleet, self.uid, self.release, self.pin, self.directory,
                                      openssl_path=OPENSSL, root_geometry=self.geometry)

    def test_same_backup_structure_is_verified_for_ram_and_ext4_legacy(self):
        for uid in ("unit1", "unit2", "unit3"):
            with self.subTest(unit=uid):
                self.backup(uid)
                result = self.verify()
                self.assertEqual(result["verified_roles"], list(self.names))
                self.assertFalse(result["restore_authorized"])
                self.assertFalse(result["write_authorized"])
                self.assertNotIn(self.document["files"]["host_key"]["sha256"], str(result))
                self.assertNotIn("opaque-demo-value", str(result))

    def test_ext4_member_cannot_be_omitted_or_truncated(self):
        self.backup("unit1")
        target = self.directory / EXT4
        with target.open("r+b") as out:
            out.truncate(2048)
        self.seal()
        with self.assertRaisesRegex(ValueError, "rollback member length"):
            self.verify()
        with target.open("r+b") as out:
            out.truncate(262144)
            out.seek(1028)
            out.write(struct.pack("<I", 65))
        self.seal()
        with self.assertRaisesRegex(ValueError, "shorter than the filesystem"):
            self.verify()
        target.unlink()
        del self.names["root"]
        self.seal()
        with self.assertRaisesRegex(ValueError, "rollback files: wrong fields"):
            self.verify()

    def test_ext4_geometry_cannot_be_inferred_from_backup_and_is_not_used_for_ram(self):
        self.backup("unit1")
        independent = self.geometry
        self.geometry = None
        with self.assertRaisesRegex(ValueError, "independent rollback ext4 geometry"):
            self.verify()
        self.geometry = dict(independent, start_sectors=independent["start_sectors"] + 512)
        with self.assertRaisesRegex(ValueError, "differs from the independent record"):
            self.verify()
        self.backup("unit2")
        self.geometry = independent
        with self.assertRaisesRegex(ValueError, "does not have an ext4"):
            self.verify()

    def test_regenerated_wrong_manifest_is_not_independent_approval(self):
        self.backup()
        pin = self.pin
        self.put("identity", b"other branch")
        self.seal()
        self.pin = pin
        with self.assertRaisesRegex(ValueError, "independent SHA-256"):
            self.verify()

    def test_wrong_media_and_wrong_env_cannot_be_pinned_as_other_machine(self):
        self.backup()
        self.document["media"] = dict(self.unit["media"], cid="f" * 32)
        self.seal()
        with self.assertRaisesRegex(ValueError, "registered machine"):
            self.verify()
        self.document["media"] = self.unit["media"]
        self.put("env", self.env.replace(b"sm1_ac213_4g", b"g12a_u211_4g"))
        self.seal()
        with self.assertRaisesRegex(ValueError, "matching boot command"):
            self.verify()

    def test_secret_perms_bad_key_and_extra_member_fail_closed(self):
        self.backup()
        key = self.directory / self.names["host_key"]
        key.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "permissions are not owner-only"):
            self.verify()
        self.put("host_key", BLOB[:-32] + bytes(32))
        self.seal()
        with self.assertRaisesRegex(ValueError, "host key differs"):
            self.verify()
        (self.directory / "unregistered-extra").touch()
        with self.assertRaisesRegex(ValueError, "unexpected member"):
            self.verify()


if __name__ == "__main__":
    unittest.main()

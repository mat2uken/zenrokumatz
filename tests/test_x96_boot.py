import base64
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_boot import verify_boot_fixture, verify_bound_boot_fixture
from x96_fleet import load_fleet
from x96_image import main
from x96_boot_observation import LinuxBootSelection
from x96_release import MANIFEST, expected_paths
from test_x96_boot_keys import BLOB, FINGERPRINT, OPENSSL, PUBLIC, SSH_PUBLIC_PREFIX
from test_x96_mount_evidence import BASE, FAT, FDINFO


def sha(data):
    return hashlib.sha256(data).hexdigest()


class BootFixtureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.medium = base / "media"
        self.medium.mkdir()
        self.observation_path = base / "observation.json"
        self.cmdline_path = base / "cmdline"
        self.fleet = load_fleet()
        self.unit_id, self.release, self.os_id = "unit3", "trial42", "b" * 64
        self.unit = self.fleet["units"][self.unit_id]
        self.unit["host_key"] = FINGERPRINT
        board = self.fleet["boards"][self.unit["board"]]
        self.names = expected_paths(self.unit_id, board)
        media = self.unit["media"]
        self.part = {"device": "/dev/mmcblk0p1", "devnum": "179:1", "index": media["partition"],
                     "fat_id": media["fat_id"], "fstype": "vfat", "start_sectors": 2048, "sectors": 262144}
        self.observed = {"schema": 1, "root_fs": "rootfs", "swap_devices": [],
                         "soc": board["soc"], "model": board["dt_model"], "mac": self.unit["mac"],
                         "phy_id": board["phy_id"], "tuners": [self.fleet["tuners"][self.unit["tuner"]]["usb_id"]],
                         "parents": [{"device": "/dev/mmcblk0", "kind": "sd", "cid": media["cid"],
                                      "sectors": media["sectors"], "partitions": [self.part]}]}
        self.private = {"schema": 2, "unit": self.unit_id, "release": self.release, "os_id": self.os_id,
                        "network": {"hostname": self.unit["hostname"], "ipv4": self.unit["ipv4"],
                                    "prefix": 24, "gateway": "192.0.2.1"},
                        "service": self.unit["service"], "tuner": self.unit["tuner"],
                        "card": {"mode": "local", "token": "be" * 32},
                        "ssh": {"host_key_b64": self.encode(BLOB),
                                "authorized_keys_b64": [self.encode(SSH_PUBLIC_PREFIX + PUBLIC)]}}
        self.members = {"kernel": b"tiny fixture Image", "dtb": b"fixture DTB",
                        "rootfs": b"fixture rootfs"}
        self.manifest = {key: self.unit[key] for key in ("board", "media", "aml_dt", "mac", "host_key", "tuner")}
        self.manifest.update(schema=1, unit=self.unit_id, release=self.release, os_id=self.os_id)
        self.write_media()
        self.fail_block_at = None

    @staticmethod
    def encode(raw):
        return base64.b64encode(raw).decode("ascii")

    def write_media(self):
        self.members["config"] = json.dumps(self.private).encode()
        for role, data in self.members.items():
            (self.medium / self.names[role]).write_bytes(data)
        self.manifest["files"] = {role: {"name": self.names[role], "bytes": len(data), "sha256": sha(data)}
                                  for role, data in self.members.items()}
        data = json.dumps(self.manifest).encode()
        (self.medium / MANIFEST).write_bytes(data)
        self.pin = sha(data)
        self.cmdline = (f"console=ttyAML0,115200n8 earlycon rdinit=/init x96.unit={self.unit_id} "
                        f'x96.release={self.release} x96.aml_dt={self.unit["aml_dt"]} x96.manifest_sha256={self.pin}')

    def validate(self):
        return verify_boot_fixture(self.fleet, self.unit_id, self.release, self.os_id, self.pin,
                                   self.cmdline, self.observed, self.medium, openssl_path=OPENSSL)

    def verify_bound(self, sample_mount, *, directory=None, selection=None, **options):
        fd = os.open(directory or self.medium, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        block = os.open(self.medium / self.names["kernel"], os.O_RDONLY)  # Ordinary file fixture.
        self.addCleanup(os.close, block)
        self.block_checks = []

        def fake_validate(selected, held):
            self.assertNotEqual(held, block)
            self.assertEqual(os.fstat(held), os.fstat(block))
            self.block_checks.append((selected, held))
            if len(self.block_checks) == self.fail_block_at:
                raise ValueError("block FD fixture rejected")

        with patch("x96_boot.validate_block_fd", side_effect=fake_validate):
            result = verify_bound_boot_fixture(
                self.fleet, self.unit_id, self.release, self.os_id, self.pin, self.cmdline,
                selection or LinuxBootSelection(self.observed, "/dev/mmcblk0p1", "179:1", 100),
                fd, block_fd=block, target=str(self.medium.resolve()),
                sample_mount=sample_mount, openssl_path=OPENSSL, **options)
        self.assertTrue(os.fstat(fd).st_mode)  # Caller-owned FDs are still valid.
        self.assertTrue(os.fstat(block).st_mode)
        return result

    def sample_mount(self, sequence=100, root_info=FDINFO):
        return BASE + FAT.replace("/run/x96boot", str(self.medium.resolve())), FDINFO, root_info, sequence

    def test_bound_mount_uses_same_fd_before_and_after_and_returns_no_permission(self):
        samples = []

        def sample(fd, root_fd, device, devnum):
            self.assertEqual((device, devnum), ("/dev/mmcblk0p1", "179:1"))
            self.assertEqual(os.fstat(fd).st_ino, os.fstat(root_fd).st_ino)
            samples.append((fd, os.fstat(fd).st_ino))
            return self.sample_mount()

        with patch("x96_boot._fd_devnum", return_value="179:1"):
            result = self.verify_bound(sample)
        self.assertEqual(len(samples), 2)
        self.assertEqual(samples[0], samples[1])
        self.assertEqual(len(self.block_checks), 2)
        self.assertEqual(self.block_checks[0], self.block_checks[1])
        self.assertFalse(result["boot_authorized"])
        self.assertFalse(result["write_authorized"])

    def test_rejected_block_fd_prevents_reads_or_success(self):
        with patch("x96_boot._fd_devnum", return_value="179:1"):
            self.fail_block_at = 1
            with (patch("x96_boot.digest_member") as reader,
                  self.assertRaisesRegex(ValueError, "block FD fixture rejected")):
                self.verify_bound(lambda *_: self.sample_mount())
            reader.assert_not_called()
            self.fail_block_at = 2
            with self.assertRaisesRegex(ValueError, "block FD fixture rejected"):
                self.verify_bound(lambda *_: self.sample_mount())
            self.assertEqual(len(self.block_checks), 2)

    def test_runtime_staging_requires_separate_filesystem_and_immutable_source_checks(self):
        from x96_runtime_stage import STAGE
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        staging = Path(tmp.name)
        fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        policy = {"schema": 1, "unit": self.unit_id, "release": self.release,
                  "prefix": 24, "gateway": "192.0.2.1", "remote_relay": None}

        with self.assertRaisesRegex(ValueError, "must not share the source mount device"):
            self.verify_bound(lambda *_: self.sample_mount(), stage_fd=fd, approved_network=policy)
        self.assertFalse((staging / STAGE).exists())

        with (patch("x96_boot._same_filesystem", return_value=False),
              patch("x96_boot._fd_devnum", return_value="179:1")):
            self.fail_block_at = 2
            with self.assertRaisesRegex(ValueError, "block FD fixture rejected"):
                self.verify_bound(lambda *_: self.sample_mount(), stage_fd=fd, approved_network=policy)
            self.assertFalse((staging / STAGE).exists())
            self.fail_block_at = None
            bad_policy = dict(policy, gateway="192.0.2.99")
            with self.assertRaises(ValueError):
                self.verify_bound(lambda *_: self.sample_mount(), stage_fd=fd, approved_network=bad_policy)
            self.assertFalse((staging / STAGE).exists())
            result = self.verify_bound(lambda *_: self.sample_mount(), stage_fd=fd, approved_network=policy)
        self.assertFalse(result["runtime_fixture"]["service_start_authorized"])
        self.assertTrue((staging / STAGE / "network.json").is_file())
        self.assertNotIn(self.private["card"]["token"], json.dumps(result))

    def test_ram_target_uses_the_ram_only_stage_without_fallback(self):
        target = "/run/x96-test-noswap"
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fd = os.open(tmp.name, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        policy = {"schema": 1, "unit": self.unit_id, "release": self.release,
                  "prefix": 24, "gateway": "192.0.2.1", "remote_relay": None}
        with (patch("x96_boot._same_filesystem", return_value=False),
              patch("x96_boot._fd_devnum", return_value="179:1"),
              patch("x96_runtime_stage.stage_runtime_ram_fixture", side_effect=ValueError("fixture not noswap")) as ram,
              patch("x96_runtime_stage.stage_runtime_fixture") as ordinary):
            with self.assertRaisesRegex(ValueError, "fixture not noswap"):
                self.verify_bound(lambda *_: self.sample_mount(), stage_fd=fd, approved_network=policy,
                                  stage_mount_target=target)
        self.assertEqual(ram.call_args.kwargs, {"mount_target": target})
        ordinary.assert_not_called()

    def test_wrong_fd_or_sequence_does_not_read_files(self):
        for fd_devnum, sequence in (("179:2", 100), ("179:1", 101)):
            with (self.subTest(fd_devnum=fd_devnum, sequence=sequence),
                  patch("x96_boot._fd_devnum", return_value=fd_devnum),
                  patch("x96_boot.digest_member") as reader, self.assertRaises(ValueError)):
                self.verify_bound(lambda *_: self.sample_mount(sequence))
            reader.assert_not_called()

    def test_sequence_change_after_read_never_returns_success(self):
        samples = iter((100, 101))
        with (patch("x96_boot._fd_devnum", return_value="179:1"),
              self.assertRaisesRegex(ValueError, "changed while reading")):
            self.verify_bound(lambda *_: self.sample_mount(next(samples)))

    def test_subdirectory_on_same_device_is_not_the_mount_root(self):
        child = self.medium / "child"
        child.mkdir()
        with (patch("x96_boot.digest_member") as reader,
              self.assertRaisesRegex(ValueError, "not the mount target")):
            self.verify_bound(lambda *_: self.sample_mount(), directory=child)
        reader.assert_not_called()

    def test_reopened_target_must_have_the_same_mount_id(self):
        root_info = FDINFO.replace("mnt_id:\t23", "mnt_id:\t24")
        with self.assertRaisesRegex(ValueError, "different mount IDs"):
            self.verify_bound(lambda *_: self.sample_mount(root_info=root_info))

    def test_disk_sequence_cannot_be_attached_to_another_selected_partition(self):
        wrong = LinuxBootSelection(self.observed, "/dev/mmcblk1p1", "179:1", 100)
        with self.assertRaisesRegex(ValueError, "selection is inconsistent"):
            self.verify_bound(lambda *_: self.sample_mount(), selection=wrong)

    def test_valid_fixture_only_returns_redacted_evidence(self):
        result = self.validate()
        self.assertEqual(result["medium"], {"device": "/dev/mmcblk0p1", "devnum": "179:1"})
        self.assertFalse(result["write_authorized"])
        self.assertFalse(result["boot_authorized"])
        raw = json.dumps(result)
        self.assertNotIn(self.private["card"]["token"], raw)
        self.assertNotIn(self.private["ssh"]["host_key_b64"], raw)

    def test_wrong_handoff_or_observed_medium_does_not_open_any_path(self):
        for break_it in (lambda: setattr(self, "cmdline", self.cmdline.replace("unit3", "unit1")),
                         lambda: self.observed["parents"][0].update(cid="9" * 32)):
            with self.subTest(change=break_it), patch("x96_boot.os.open") as open_file:
                cmdline = self.cmdline
                break_it()
                with self.assertRaises(ValueError):
                    self.validate()
                open_file.assert_not_called()
                self.cmdline = cmdline

    def test_rehashed_manifest_from_the_same_medium_is_not_an_approval(self):
        approved, old_cmdline = self.pin, self.cmdline
        self.private["card"]["token"] = "ef" * 32
        self.write_media()
        self.assertNotEqual(self.pin, approved)
        self.pin = approved
        self.cmdline = old_cmdline
        with self.assertRaisesRegex(ValueError, "manifest differs from the independent"):
            self.validate()

    def test_each_role_is_checked_even_when_filename_is_correct(self):
        for role, name in self.names.items():
            target = self.medium / name
            saved = target.read_bytes()
            target.write_bytes(bytes((saved[0] ^ 1,)) + saved[1:])
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, f"SHA-256 mismatch: {role}"):
                self.validate()
            target.write_bytes(saved)

    def test_public_lab_config_or_wrong_private_key_is_not_accepted(self):
        original = self.private.copy()
        self.private = {"schema": 1, "unit": self.unit_id, "release": self.release, "os_id": self.os_id}
        self.write_media()
        with self.assertRaises(ValueError):
            self.validate()
        self.private = original
        self.private["ssh"]["host_key_b64"] = self.encode(BLOB[:-32] + bytes(32))
        self.write_media()
        with self.assertRaises(ValueError) as error:
            self.validate()
        self.assertNotIn(self.private["ssh"]["host_key_b64"], str(error.exception))

    def test_symlink_and_unexpected_file_fail_closed(self):
        for name in ("extra", self.names["dtb"]):
            with self.subTest(name=name):
                target = self.medium / name
                if target.exists():
                    target.unlink()
                target.symlink_to(self.cmdline_path)
                with self.assertRaises((OSError, ValueError)):
                    self.validate()
                target.unlink()

    def test_special_file_member_is_rejected_without_opening_it(self):
        target = self.medium / self.names["config"]
        target.unlink()
        os.mkfifo(target)
        with self.assertRaisesRegex(ValueError, "invalid member"):
            self.validate()

    def test_total_sizes_must_fit_in_the_registered_fat(self):
        self.manifest["files"]["kernel"]["bytes"] = 80 * 1024 * 1024
        self.manifest["files"]["rootfs"]["bytes"] = 80 * 1024 * 1024
        altered = json.dumps(self.manifest).encode()
        (self.medium / MANIFEST).write_bytes(altered)
        self.cmdline = self.cmdline.replace(self.pin, sha(altered))
        self.pin = sha(altered)
        with self.assertRaisesRegex(ValueError, "FAT payload budget"):
            self.validate()

    def test_cli_checks_external_pin_and_cmdline_before_observation(self):
        args = ["check-boot-fixture", "--unit", self.unit_id, "--release", self.release,
                "--os-id", self.os_id, "--manifest-sha256", self.pin,
                "--cmdline-file", str(self.cmdline_path), "--observation-file", str(self.observation_path),
                "--fixture-directory", str(self.medium), "--openssl", str(OPENSSL)]
        self.cmdline_path.write_text(self.cmdline + "\n\n")
        with patch("x96_image.load_fleet", return_value=self.fleet), redirect_stderr(io.StringIO()) as error:
            self.assertEqual(main(args), 2)
        self.assertIn("cmdline", error.getvalue())  # Observation path does not exist yet.
        self.cmdline_path.write_text(self.cmdline + "\n")
        self.observation_path.write_text(json.dumps(self.observed))
        with patch("x96_image.load_fleet", return_value=self.fleet), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args), 0)
        self.assertFalse(json.loads(output.getvalue())["boot_authorized"])

    def test_cli_refuses_device_operations_and_missing_external_pin(self):
        for command in (("check-boot-fixture", "--unit", "unit3"), ("boot", "--unit", "unit3")):
            result = subprocess.run([sys.executable, "-B", str(ROOT / "tools/x96_image.py"), *command],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()

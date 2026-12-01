import hashlib
import importlib.util
import io
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'write-sd.py'
spec = importlib.util.spec_from_file_location('write_sd', SCRIPT)
write_sd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(write_sd)


class WriteSdTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.image = Path(self.temp.name) / 'sdcard.img'
        self.data = b'linux sd image content'
        self.image.write_bytes(self.data)
        self.digest = hashlib.sha256(self.data).hexdigest()
        (self.image.parent / 'SHA256SUMS').write_text(f'{self.digest}  {self.image.name}\n')
        self.disk = {'DeviceNode': '/dev/disk9', 'WholeDisk': True, 'Internal': False,
                     'VirtualOrPhysical': 'Physical', 'Writable': True, 'TotalSize': 1024,
                     'MediaName': 'Test card'}

    def run_main(self, *flags, readback=None, reader_exit=0, fsck_error=False):
        argv = ['write-sd.py', '--image', str(self.image), '--device', '/dev/disk9', *flags]
        reader = Mock()
        reader.stdout = io.BytesIO(self.data if readback is None else readback)
        reader.wait.return_value = reader_exit
        def disk_info(command):
            if command[-1] == '/dev/disk9s1':
                return plistlib.dumps({'MountPoint': str(self.image.parent / 'mount')})
            return plistlib.dumps(self.disk)

        def run_command(command, **kwargs):
            if fsck_error and command[1:3] == ['/sbin/fsck_msdos', '-n']:
                raise subprocess.CalledProcessError(1, command)

        with patch.object(sys, 'platform', 'darwin'), patch.object(sys, 'argv', argv), \
             patch.object(write_sd.subprocess, 'check_output', side_effect=disk_info) as info, \
             patch.object(write_sd.subprocess, 'run', side_effect=run_command) as run, \
             patch.object(write_sd.subprocess, 'Popen', return_value=reader) as popen, \
             patch('sys.stdout', new_callable=io.StringIO):
            def wait_and_check_eject():
                self.assertNotIn(['diskutil', 'eject', '/dev/disk9'],
                                 [call.args[0] for call in run.call_args_list])
                return reader_exit
            reader.wait.side_effect = wait_and_check_eject
            try:
                write_sd.main()
            finally:
                self.calls = (info, run, popen)
        return run, popen

    def test_disk_checks(self):
        write_sd.check_disk(self.disk, '/dev/disk9', len(self.data))
        cases = [
            ({'Internal': True}, '/dev/disk9'),
            ({'WholeDisk': False}, '/dev/disk9s1'),
            ({'VirtualOrPhysical': 'Virtual'}, '/dev/disk9'),
            ({'TotalSize': len(self.data) - 1}, '/dev/disk9'),
        ]
        for change, device in cases:
            with self.subTest(change=change, device=device):
                with self.assertRaises(ValueError):
                    write_sd.check_disk({**self.disk, **change}, device, len(self.data))

    def test_dry_run_does_not_mutate_disk(self):
        run, popen = self.run_main()
        run.assert_not_called()
        popen.assert_not_called()
        self.calls[0].assert_called_once_with(['diskutil', 'info', '-plist', '/dev/disk9'])

    def test_bad_manifest_prevents_mutation(self):
        (self.image.parent / 'SHA256SUMS').write_text(f'{"0" * 64}  {self.image.name}\n')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.run_main('--verify-only')
        self.calls[1].assert_not_called()
        self.calls[2].assert_not_called()

    def test_legacy_write_actions_stop_before_querying_any_device(self):
        for flags in (("--erase",), ("--update-boot",), ("--only", "Image")):
            with self.subTest(flags=flags), self.assertRaises(SystemExit) as refused:
                self.run_main(*flags)
            self.assertEqual(refused.exception.code, 2)
            for call in self.calls:
                call.assert_not_called()

    def test_readback_uses_no_mount_or_eject(self):
        run, popen = self.run_main("--verify-only", readback=self.data + b"padding")
        run.assert_not_called()
        popen.assert_called_once_with(["sudo", "/bin/dd", "if=/dev/rdisk9", "bs=4m", "count=1"],
                                      stdout=write_sd.subprocess.PIPE)

    def test_readback_rejects_changed_or_short_bytes_or_failed_reader(self):
        for actual, exit_code in ((b"x" + self.data[1:], 0), (self.data[:-1], 0), (self.data, 1)):
            with self.subTest(actual=actual, exit_code=exit_code), self.assertRaisesRegex(RuntimeError, "bytes do not match"):
                self.run_main("--verify-only", readback=actual, reader_exit=exit_code)
            self.calls[1].assert_not_called()


if __name__ == "__main__":
    unittest.main()

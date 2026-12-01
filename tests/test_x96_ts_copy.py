"""Synthetic two-program TS fixtures; never read a tuner or broadcast recording."""
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import load_fleet
from x96_image import main
from x96_ts_copy import PACKET, check_ts_copy

MAIN = (35856, "1280x720", "800", 0x120, 0x121)
LOW = (36240, "320x180", "400", 0x220, 0x221)


class TsCopyTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.tmp = Path(sandbox.name)
        self.fleet = load_fleet()
        self.ts = self.tmp / "fixture.ts"

    def pinned(self, data):
        self.ts.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def test_unregistered_unit_stops_before_open_or_probe(self):
        with (patch("x96_ts_copy.pinned_regular_snapshot") as read, patch("x96_ts_copy.run_fd_probe") as probe,
              self.assertRaises(ValueError)):
            check_ts_copy(self.fleet, "unit9", self.ts, ts_sha256="0" * 64, ffprobe=Path("/unused"))
        read.assert_not_called()
        probe.assert_not_called()

    def test_sha_and_packet_boundaries_stop_before_probe(self):
        data = (b"\x47" + bytes(PACKET - 1)) * 6
        with patch("x96_ts_copy.run_fd_probe") as probe:
            pin = self.pinned(data)
            with self.assertRaisesRegex(ValueError, "independent TS SHA-256"):
                check_ts_copy(self.fleet, "unit3", self.ts, ts_sha256="0" * 64, ffprobe=Path("/unused"))
            for bad, expected in ((data[:-1], "whole number"),
                                  (data[:PACKET] + b"\x00" + data[PACKET + 1:], "packet boundary")):
                with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                    check_ts_copy(self.fleet, "unit3", self.ts, ts_sha256=self.pinned(bad), ffprobe=Path("/unused"))
            probe.assert_not_called()
        self.assertNotEqual(pin, hashlib.sha256(data[:-1]).hexdigest())

    def generate(self, ffmpeg, services):
        command = [ffmpeg, "-v", "error", "-y"]
        for _, size, tone, _, _ in services:
            command += ["-f", "lavfi", "-i", f"color=size={size}:rate=12",
                        "-f", "lavfi", "-i", f"sine=frequency={tone}"]
        for i, (sid, _, _, video, audio) in enumerate(services):
            command += ["-map", f"{2 * i}:v", "-map", f"{2 * i + 1}:a",
                        "-streamid", f"{2 * i}:{video}", "-streamid", f"{2 * i + 1}:{audio}",
                        "-program", f"program_num={sid}:st={2 * i}:st={2 * i + 1}"]
        command += ["-c:v", "mpeg2video", "-c:a", "aac", "-threads", "2", "-t", "1", str(self.ts)]
        subprocess.run(command, check=True, capture_output=True, timeout=30)
        return hashlib.sha256(self.ts.read_bytes()).hexdigest()

    def test_real_probe_selects_both_streams_from_the_same_sid_in_either_order(self):
        ffmpeg, ffprobe = (shutil.which(name) for name in ("ffmpeg", "ffprobe"))
        if not ffmpeg or not ffprobe:
            self.skipTest("ffmpeg/ffprobe unavailable")
        protocols = subprocess.run([ffprobe, "-protocols"], check=True, capture_output=True, text=True, timeout=10)
        if "fd" not in protocols.stdout.split():
            self.skipTest("ffprobe has no seekable fd protocol")
        for services in ((MAIN, LOW), (LOW, MAIN), (LOW,), ((MAIN[0], *LOW[1:]),)):
            with self.subTest(order=services):
                pin = self.generate(ffmpeg, services)
                fixture = subprocess.run([ffprobe, "-v", "error", "-show_entries", "program=program_id",
                                          "-of", "json", str(self.ts)], check=True, capture_output=True, timeout=10)
                self.assertEqual([p["program_id"] for p in json.loads(fixture.stdout)["programs"]],
                                 [p[0] for p in services])
                args = ["check-ts-copy", "--unit", "unit3", "--ts", str(self.ts), "--ts-sha256", pin,
                        "--ffprobe", ffprobe]
                with (patch("sys.stdout", new_callable=io.StringIO) as out,
                      patch("sys.stderr", new_callable=io.StringIO) as err):
                    code = main(args)
                if len(services) == 1:
                    self.assertEqual(code, 2, err.getvalue())
                    expected = "target SID absent" if services == (LOW,) else "target SID video width"
                    self.assertIn(expected, err.getvalue())
                    self.assertEqual(out.getvalue(), "")
                else:
                    self.assertEqual(code, 0, err.getvalue())
                    result = json.loads(out.getvalue())
                    self.assertEqual((result["sid"], result["video_pid"], result["audio_pid"]),
                                     (MAIN[0], *MAIN[3:]))
                    self.assertFalse(result["launch_authorized"])
                    self.assertFalse(result["write_authorized"])
                self.assertEqual(hashlib.sha256(self.ts.read_bytes()).hexdigest(), pin)


if __name__ == "__main__":
    unittest.main()

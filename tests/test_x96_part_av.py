"""Synthetic MP4 fixtures; no live recording or stream is opened."""
import hashlib
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import load_fleet
from x96_image import main
from x96_part_av import _check_mp4_boxes, _read_streams, check_part_av


def _box(kind, data=b"test"):
    return struct.pack(">I4s", 8 + len(data), kind) + data


class PartAvTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "part.mp4"
        self.mp4 = b"".join(_box(kind) for kind in (b"ftyp", b"moov", b"mdat"))
        self.path.write_bytes(self.mp4)
        self.pin = hashlib.sha256(self.mp4).hexdigest()
        self.report = {"streams": [dict(codec_type="video", codec_name="h264", width=1440, height=1080,
                                       nb_read_frames="30"),
                                   dict(codec_type="audio", codec_name="aac", channels=2, nb_read_frames="79")]}

    def test_accepts_only_complete_final_mp4_boxes(self):
        self.assertIsNone(_check_mp4_boxes(io.BytesIO(self.mp4), len(self.mp4)))
        for bad in (self.mp4[:-1], self.mp4 + b"more", _box(b"ftyp") + _box(b"moov") + _box(b"moof") + _box(b"mdat"),
                    self.mp4[:-12] + bytes(4) + b"mdat" + b"data"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                _check_mp4_boxes(io.BytesIO(bad), len(bad))

    def test_pin_is_checked_before_probe_and_no_links_are_accepted(self):
        with patch("x96_part_av._probe") as probe:
            self.path.write_bytes(self.mp4[:-1] + b"A")
            with self.assertRaisesRegex(ValueError, "independent MP4 SHA-256"):
                check_part_av(self.path, mp4_sha256=self.pin, ffprobe=Path("/not-used"))
            alias = self.path.with_name("alias.mp4")
            alias.symlink_to(self.path)
            with self.assertRaisesRegex(ValueError, "expected regular file"):
                check_part_av(alias, mp4_sha256=self.pin, ffprobe=Path("/not-used"))
        probe.assert_not_called()

    def test_probe_gets_pinned_private_copy_not_a_source_filename(self):
        def probe(snapshot, ffprobe):
            self.path.write_bytes(b"not a recording")
            self.assertEqual(snapshot.read(), self.mp4)
            return json.dumps(self.report).encode()

        with patch("x96_part_av._probe", side_effect=probe):
            result = check_part_av(self.path, mp4_sha256=self.pin, ffprobe=Path("/not-used"))
        self.assertEqual(result["mp4_sha256"], self.pin)
        self.assertEqual((result["video"]["width"], result["audio"]["decoded_frames"]), (1440, 79))
        self.assertNotIn(str(self.path), str(result))

    def test_requires_real_video_audio_and_bounded_positive_counts(self):
        video, audio = self.report["streams"]
        invalid = ([dict(video, width=320, height=180), audio], [video], [video, video],
                   [video, dict(audio, nb_read_frames="0")], [dict(video, nb_read_frames=True), audio],
                   [video, dict(audio, codec_name="unknown")])
        for streams in invalid:
            with self.subTest(streams=streams), self.assertRaises(ValueError):
                _read_streams(json.dumps({"streams": streams}).encode())
        with self.assertRaisesRegex(ValueError, "duplicate fields"):
            _read_streams(b'{"streams": [], "streams": []}')

    def test_cli_needs_both_independent_copies_and_matching_eit(self):
        fleet = load_fleet()
        unit = fleet["units"]["unit1"]
        service = fleet["services"][unit["service"]]
        station = {"serviceId": service["sid"], "networkId": service["network_id"]}
        record = {"schemaVersion": 1, "state": "complete", "partialStart": False, "partialEnd": False,
                  "missingFragments": 0, "service": dict(station, channel={"channel": service["channel"]}),
                  "program": dict(station, id=123456789, eventId=1024, name="fixture-private-title")}
        sidecar = self.path.with_suffix(".json")
        raw = json.dumps(record).encode()
        sidecar.write_bytes(raw)
        args = ["check-part-copy", "--unit", "unit1", "--mp4", str(self.path), "--mp4-sha256", self.pin,
                "--sidecar", str(sidecar), "--sidecar-sha256", hashlib.sha256(raw).hexdigest(),
                "--ffprobe", "/fixture-tool"]
        with (patch("sys.stdout", new_callable=io.StringIO) as stdout,
              patch("sys.stderr", new_callable=io.StringIO) as stderr,
              patch("x96_part_av._probe", return_value=json.dumps(self.report).encode()) as probe):
            self.assertEqual(main([*args, "--event-id", "1023"]), 2)
            self.assertIn("eventId", stderr.getvalue())
            probe.assert_not_called()
            self.assertEqual(main([*args, "--event-id", "1024"]), 0)
            probe.assert_called_once()
            result = json.loads(stdout.getvalue())
        self.assertEqual(result["metadata"]["event_id"], 1024)
        self.assertFalse(result["deploy_authorized"])
        self.assertNotIn("fixture-private-title", str(result))

    def test_probe_limits_output_and_runtime_without_leaking_decoder_error(self):
        ffprobe = self.path.with_name("fixture-probe")
        for command, error in (("/usr/bin/printf fixture-sensitive-path >&2", "decode or input error"),
                               ("/usr/bin/printf 12345", "size limit"),
                               ("exec /bin/sleep 10", "offline time limit")):
            with self.subTest(error=error):
                ffprobe.write_text(f"#!/bin/sh\n{command}\n")
                ffprobe.chmod(0o700)
                with (patch("x96_part_av.MAX_REPORT", 4), patch("x96_part_av.PROBE_TIMEOUT", 0.5),
                      self.assertRaisesRegex(ValueError, error) as raised):
                    check_part_av(self.path, mp4_sha256=self.pin, ffprobe=ffprobe)
                self.assertNotIn("fixture-sensitive-path", str(raised.exception))

    def test_real_probe_decodes_synthetic_mp4_and_rejects_low_resolution_or_missing_audio(self):
        ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("ffmpeg/ffprobe unavailable")
        features = subprocess.run([ffprobe, "-protocols"], check=True, capture_output=True, text=True, timeout=10)
        if "fd" not in features.stdout.split():
            self.skipTest("ffprobe has no seekable fd protocol")
        for size, audio, err in (("1280x720", True, None), ("320x180", True, "video width"),
                                 ("1280x720", False, "one video and one audio")):
            with self.subTest(size=size, audio=audio):
                command = [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"color=size={size}:rate=12"]
                if audio:
                    command += ["-f", "lavfi", "-i", "sine=frequency=450", "-c:a", "aac"]
                command += ["-t", "1", "-c:v", "libx264", "-threads", "2", "-movflags", "+faststart", str(self.path)]
                try:
                    subprocess.run(command, check=True, capture_output=True, timeout=30)
                except subprocess.CalledProcessError as exc:
                    if b"Unknown encoder" in exc.stderr and b"libx264" in exc.stderr:
                        self.skipTest("ffmpeg has no libx264 encoder")
                    raise
                sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
                if err:
                    with self.assertRaisesRegex(ValueError, err):
                        check_part_av(self.path, mp4_sha256=sha, ffprobe=Path(ffprobe))
                else:
                    result = check_part_av(self.path, mp4_sha256=sha, ffprobe=Path(ffprobe))
                    self.assertEqual(result["video"]["decoded_frames"], 12)
                    self.assertGreater(result["audio"]["decoded_frames"], 1)

    def test_native_nas_finalizer_produces_an_accepted_complete_copy(self):
        ffmpeg, ffprobe, cc = (shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "cc"))
        if not (ffmpeg and ffprobe and cc):
            self.skipTest("ffmpeg/ffprobe/C compiler unavailable")
        features = subprocess.run([ffprobe, "-protocols"], check=True, capture_output=True, text=True, timeout=10)
        if "fd" not in features.stdout.split():
            self.skipTest("ffprobe has no seekable fd protocol")
        fragmented = self.path.with_suffix(".fmp4")
        command = [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=size=1280x720:rate=12",
                   "-f", "lavfi", "-i", "sine=frequency=450", "-c:a", "aac", "-t", "1",
                   "-c:v", "libx264", "-threads", "2", "-bf", "0", "-g", "12",
                   "-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", str(fragmented)]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=30)
        except subprocess.CalledProcessError as exc:
            if b"Unknown encoder" in exc.stderr and b"libx264" in exc.stderr:
                self.skipTest("ffmpeg has no libx264 encoder")
            raise
        native = ROOT / "nas/src"
        harness = self.path.with_suffix(".c")
        harness.write_text('#include "fmp4_to_mp4.h"\n'
                           'int main(int n, char **a) { return n != 3 || fmp4_to_mp4_finalize(a[1], a[2], 0); }\n')
        binary = self.path.with_suffix(".out")
        subprocess.run([cc, "-I", str(native), str(harness), str(native / "fmp4_to_mp4.c"), "-o", str(binary)],
                       check=True, capture_output=True, timeout=30)
        self.path.unlink()
        subprocess.run([str(binary), str(fragmented), str(self.path)], check=True, capture_output=True, timeout=10)
        self.assertTrue(fragmented.is_file())
        sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        result = check_part_av(self.path, mp4_sha256=sha, ffprobe=Path(ffprobe))
        self.assertEqual(result["video"]["decoded_frames"], 12)
        self.assertGreater(result["audio"]["decoded_frames"], 1)


if __name__ == "__main__":
    unittest.main()

"""Synthetic tests for one pinned TS supplying both A/V and EIT identity."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_eit_sections import schedule_eit, section

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_eit_evidence import check_eit_report
from x96_fleet import load_fleet
from x96_part_metadata import check_part_metadata
from x96_ts_copy import check_ts_copy

AT_MS = 1760000000000
SID = 35864
PMT = 0x1001
EIT = {"service_id": SID, "pmt_pid": PMT, "network_id": 32195, "ts_id": 0x7DC3, "event_id": 600}


def encoded(value):
    return json.dumps(value).encode()


class EitEvidenceTests(unittest.TestCase):
    def test_report_binds_service_pmt_network_and_registered_tsid(self):
        selected = {"sid": SID, "pmt_pid": PMT}
        service = {"network_id": EIT["network_id"], "tsid": EIT["ts_id"]}
        self.assertEqual(check_eit_report(encoded(EIT), selected, service), EIT)
        for key in ("service_id", "pmt_pid", "network_id", "ts_id"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "differs"):
                check_eit_report(encoded(dict(EIT, **{key: EIT[key] + 1})), selected, service)
        for raw in (encoded(dict(EIT, event_id=True)), encoded({**EIT, "title": "private"}),
                    b'{"event_id": 3, "event_id": 4}', bytes(1025)):
            with self.subTest(length=len(raw)), self.assertRaises(ValueError):
                check_eit_report(raw, selected, service)

    def test_eit_tool_and_time_are_an_atomic_preflight_pair(self):
        fleet = load_fleet()
        for opts, label in (({"at_ms": AT_MS}, "supplied together"),
                            ({"eit_watch": Path("/test")}, "supplied together"),
                            ({"eit_watch": Path("/test"), "at_ms": True}, "Unix milliseconds")):
            with self.subTest(opts=opts), patch("x96_ts_copy.pinned_regular_snapshot") as snapshot:
                with self.assertRaisesRegex(ValueError, label):
                    check_ts_copy(fleet, "unit1", Path("/unused.ts"), ts_sha256="0" * 64,
                                  ffprobe=Path("/unused"), **opts)
                snapshot.assert_not_called()

    def test_both_probes_share_exact_pinned_bytes_even_if_original_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            ts = Path(temp) / "fixture.ts"
            copied = (b"\x47" + b"x" * 187) * 3
            ts.write_bytes(copied)
            observations = []

            def read(snapshot):
                observations.append(snapshot)
                snapshot.seek(0)
                self.assertEqual(snapshot.read(), copied)

            def av(snapshot, _ffprobe, _options, **_limits):
                read(snapshot)
                ts.write_bytes(b"different source now")
                return b"{}"

            def eit(snapshot, _exe, options, **_limits):
                read(snapshot)
                self.assertEqual(options, ["--inspect-service", str(SID), "--at-ms", str(AT_MS)])
                return encoded(EIT)

            with (patch("x96_ts_copy.run_fd_probe", side_effect=av),
                  patch("x96_ts_copy.select_ts_program", return_value={"sid": SID, "pmt_pid": PMT}),
                  patch("x96_eit_evidence.run_offline_probe", side_effect=eit)):
                result = check_ts_copy(load_fleet(), "unit1", ts, ts_sha256=hashlib.sha256(copied).hexdigest(),
                                       ffprobe=Path("/mock-ffprobe"), eit_watch=Path("/mock-eit"), at_ms=AT_MS)
            self.assertEqual(result["eit"], {**EIT, "at_ms": AT_MS})
            self.assertEqual(len(observations), 2)
            self.assertIs(observations[0], observations[1])
            self.assertEqual(ts.read_bytes(), b"different source now")

    def test_same_synthetic_ts_links_real_ffprobe_eit_and_nas_sidecar(self):
        ffmpeg, ffprobe, cc = (shutil.which(name) for name in ("ffmpeg", "ffprobe", "cc"))
        if not (ffmpeg and ffprobe and cc):
            self.skipTest("ffmpeg/ffprobe/C compiler unavailable")
        protocols = subprocess.run([ffprobe, "-protocols"], check=True, capture_output=True, text=True, timeout=10)
        if "fd" not in protocols.stdout.split():
            self.skipTest("ffprobe has no seekable fd protocol")
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            ts, eit_watch = directory / "fixture.ts", directory / "eit_watch"
            source = ROOT / "package/stb-streamer/src"
            logo = ROOT / "package/pix-tuner/logo"
            compiled = subprocess.run([cc, "-std=c11", "-D_POSIX_C_SOURCE=200809L", "-I" + str(logo), "-I" + str(source),
                                       str(source / "eit_watch.c"), str(source / "arib_text.c"),
                                       *(str(logo / name) for name in ("logo_cdt.c", "logo_store.c", "ts_section.c")),
                                       "-o", str(eit_watch)], capture_output=True, text=True, timeout=30)
            self.assertEqual(compiled.returncode, 0, compiled.stderr)
            low_sid = SID + 384
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=size=320x180:rate=12",
                            "-f", "lavfi", "-i", "sine=frequency=400",
                            "-f", "lavfi", "-i", "color=size=1280x720:rate=12",
                            "-f", "lavfi", "-i", "sine=frequency=800",
                            "-map", "0:v", "-map", "1:a", "-map", "2:v", "-map", "3:a",
                            "-program", f"program_num={low_sid}:st=0:st=1",
                            "-program", f"program_num={SID}:st=2:st=3",
                            "-c:v", "mpeg2video", "-c:a", "aac", "-threads", "2", "-t", "1",
                            "-mpegts_transport_stream_id", str(EIT["ts_id"]),
                            "-mpegts_original_network_id", str(EIT["network_id"]),
                            "-mpegts_pmt_start_pid", hex(PMT - 1), str(ts)],
                           check=True, capture_output=True, timeout=30)
            low = schedule_eit(sid=low_sid, events=[(100, AT_MS - 10000, 600000, "LOW")])
            high = schedule_eit(sid=SID, events=[(600, AT_MS - 10000, 600000, "MAIN")])
            with ts.open("ab") as append:
                append.write(section(0x12, low + high))
            raw = ts.read_bytes()
            pin = hashlib.sha256(raw).hexdigest()
            fleet = load_fleet()
            result = check_ts_copy(fleet, "unit1", ts, ts_sha256=pin, ffprobe=Path(ffprobe),
                                   eit_watch=eit_watch, at_ms=AT_MS)
            self.assertEqual(result["eit"], {**EIT, "at_ms": AT_MS})
            self.assertEqual((result["video_pid"], result["audio_pid"]), (0x102, 0x103))
            self.assertFalse(result["launch_authorized"])
            station = {"serviceId": SID, "networkId": EIT["network_id"]}
            meta = {"schemaVersion": 1, "state": "complete", "partialStart": False, "partialEnd": False,
                    "missingFragments": 0, "service": dict(station, channel={"channel": "17"}),
                    "program": dict(station, id=1010000600, eventId=EIT["event_id"])}
            nas_bytes = encoded(meta)
            nas_pin = hashlib.sha256(nas_bytes).hexdigest()
            event_id = result["eit"]["event_id"]
            self.assertEqual(check_part_metadata(fleet, "unit1", nas_bytes, sidecar_sha256=nas_pin,
                                                expected_event_id=event_id)["event_id"], event_id)
            with self.assertRaisesRegex(ValueError, "program.eventId"):
                check_part_metadata(fleet, "unit1", nas_bytes, sidecar_sha256=nas_pin, expected_event_id=100)
            self.assertEqual(ts.read_bytes(), raw)
            self.assertEqual({p.name for p in directory.iterdir()}, {ts.name, eit_watch.name})


if __name__ == "__main__":
    unittest.main()

"""Offline checks for the passive recording flow and retired unit-3 entry."""

import io
import json
import os
import runpy
import sys
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import x96_acceptance as acceptance
from x96_fleet import load_fleet

NAS_URL = "http://192.0.2.80:40776/api/nodes"
UNITS = {
    "unit1": ("192.0.2.109", 40774, "17", 35864),
    "unit2": ("192.0.2.123", 40774, "BS09_0", 211),
    "unit3": ("192.0.2.56", 40774, "15", 35856),
}


def status(channel, pushed):
    return {"channel": channel, "capturing": True, "readers": 1,
            "totalPushed": pushed, "totalDropped": 38}


def node(host, port, channel):
    return {"id": f"{host}-{channel}", "host": host, "port": port, "channel": channel,
            "enabled": True, "recording": True, "state": "recording"}


def as_body(value):
    return value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")


class PassiveRecording(unittest.TestCase):
    def setUp(self):
        self.fleet = load_fleet()
        self.active = node(*UNITS["unit3"][:3])

    def observe(self, unit_id="unit3", *, first=None, second=None, program=None, nodes=None):
        host, port, channel, sid = UNITS[unit_id]
        base = f"http://{host}:{port}"
        if program is None:
            program = f"service={sid}\nevent=10\nname=番組\n".encode("utf-8")
        if nodes is None:
            # A disabled historical channel on the same host is not a competing node.
            old = {**node(host, port, "20"), "enabled": False, "recording": False, "state": "stopped"}
            nodes = [old, node(host, port, channel), node("192.0.2.200", port, channel)]
        expected = iter([
            (base + "/v1/status", 4096, as_body(status(channel, 10) if first is None else first)),
            (base + "/v1/status", 4096, as_body(status(channel, 13) if second is None else second)),
            (base + "/v1/program", 4096, as_body(program)),
            (NAS_URL, 65536, as_body(nodes)),
        ])
        events = []

        def get(url, *, max_bytes):
            expected_url, limit, body = next(expected)
            self.assertEqual((url, max_bytes), (expected_url, limit))
            events.append(url)
            return body

        with (mock.patch("socket.create_connection", side_effect=AssertionError("real HTTP forbidden")),
              mock.patch("subprocess.Popen", side_effect=AssertionError("process launch forbidden"))):
            result = acceptance.check_recording(self.fleet, unit_id, http_get=get, sleep=events.append)
        self.assertEqual(events, [base + "/v1/status", 40, base + "/v1/status", base + "/v1/program", NAS_URL])
        self.assertIsNone(next(expected, None))
        return result

    def test_all_three_units_accept_only_inventory_assignment(self):
        for unit_id, (host, port, channel, sid) in UNITS.items():
            with self.subTest(unit=unit_id):
                result = self.observe(unit_id)
                self.assertEqual(result, json.loads(json.dumps(result)))
                self.assertEqual((result["unit"], result["host"], result["port"],
                                  result["channel"], result["sid"]), (unit_id, host, port, channel, sid))
                self.assertEqual(result["status_before"], status(channel, 10))
                self.assertEqual(result["status_after"], status(channel, 13))
                self.assertEqual(result["pushed_delta"], 3)
                self.assertEqual(result["interval_seconds"], 40)
                self.assertEqual(result["nas"], node(host, port, channel))
                self.assertIn("not boot artifact/SHA, A/V or CM", result["scope"])

    def test_unregistered_unit_and_nonliteral_inventory_do_not_request(self):
        get = mock.Mock(side_effect=AssertionError("HTTP forbidden"))
        sleep = mock.Mock()
        with self.assertRaisesRegex(ValueError, "unregistered unit"):
            acceptance.check_recording(self.fleet, "unit4", http_get=get, sleep=sleep)
        self.fleet["units"]["unit3"]["ipv4"] = "192.0.2.56@other-host"
        with self.assertRaisesRegex(ValueError, "invalid IPv4"):
            acceptance.check_recording(self.fleet, "unit3", http_get=get, sleep=sleep)
        get.assert_not_called()
        sleep.assert_not_called()

    def test_counters_reject_stagnation_short_progress_and_regression(self):
        for pushed in (10, 12, 7):
            with self.subTest(pushed=pushed), self.assertRaisesRegex(ValueError, "totalPushed.*at least 3"):
                self.observe(second=status("15", pushed))
        for dropped in (37, 39):
            with self.subTest(dropped=dropped), self.assertRaisesRegex(ValueError, "totalDropped changed"):
                self.observe(second={**status("15", 13), "totalDropped": dropped})

    def test_both_samples_require_strict_types_and_expected_capture(self):
        bad_fields = {
            "capturing": (False, 1, "true"), "channel": (15, "17"),
            "readers": (True, "1", 1.0, 0, 2),
            "totalPushed": (True, "13", 13.0, -1, 2**64),
            "totalDropped": (None, -1, 2**64),
        }
        for sample in ("first", "second"):
            for key, values in bad_fields.items():
                for value in values:
                    with self.subTest(sample=sample, key=key, value=value), self.assertRaisesRegex(ValueError, key):
                        self.observe(**{sample: {**status("15", 13), key: value}})

    def test_invalid_status_responses_fail_closed(self):
        for body in (b"{}", b"[]", b"null", b"not json", b"\xff", b" " * 4097,
                     b'{"channel":"17","channel":"15"}', b'{"extra":NaN}'):
            with self.subTest(body=body[:64]), self.assertRaisesRegex(ValueError, "/v1/status"):
                self.observe(first=body)

    def test_program_requires_one_decimal_sid_matching_inventory(self):
        with self.assertRaisesRegex(ValueError, "service is 35864; expected 35856"):
            self.observe(program=b"service=35864\n")
        for body in (b"", b"name=service=35856\n", b"service=35856\nservice=35856\n",
                     b"service=35856\nservice=\n", b"service=0x8c10\n", b"service=99999\n",
                     b"service=0\n", b"service=35856\x00\n"):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, "/v1/program"):
                self.observe(program=body)

    def test_nas_rejects_no_enabled_match_and_competing_matches(self):
        cases = ([], [{**self.active, "enabled": False}], [self.active, self.active],
                 [self.active, node("192.0.2.56", 40774, "17")],
                 [node("192.0.2.200", 40774, "15")])
        for rows in cases:
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "expected one enabled node"):
                self.observe(nodes=rows)

    def test_nas_rejects_type_and_assignment_mismatches(self):
        bad_fields = {
            "id": ("", 17), "host": (None, 56), "port": (40775, "40774", 40774.0),
            "channel": ("17", 15), "enabled": (1, "true"),
            "recording": (False, 1, None), "state": ("waiting", False),
        }
        for key, values in bad_fields.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, "/api/nodes"):
                    self.observe(nodes=[{**self.active, key: value}])
        for bad in ({"nodes": [self.active]}, [None], [self.active] * 17):
            with self.subTest(bad=type(bad)), self.assertRaisesRegex(ValueError, "/api/nodes"):
                self.observe(nodes=bad)

    def test_transport_failure_is_reported_before_sleep(self):
        for failure in (TimeoutError("timed out"), urllib.error.URLError("offline")):
            with self.subTest(failure=failure), self.assertRaisesRegex(ValueError, "/v1/status: HTTP request failed"):
                acceptance.check_recording(self.fleet, "unit3", http_get=mock.Mock(side_effect=failure),
                                           sleep=mock.Mock(side_effect=AssertionError("sleep forbidden")))


class HttpBoundary(unittest.TestCase):
    def request(self, reply, limit=4096):
        # Feed a response through the real urllib handlers without opening a socket.
        fake = mock.Mock()
        fake.makefile.return_value = io.BytesIO(reply)
        proxy_env = {"http_proxy": "http://127.0.0.1:8080", "HTTP_PROXY": "http://127.0.0.1:8080",
                     "no_proxy": "", "NO_PROXY": ""}
        with mock.patch.dict(os.environ, proxy_env), mock.patch("socket.create_connection", return_value=fake) as connect:
            try:
                return acceptance._get_text(acceptance._http_get, "http://192.0.2.56:40774/v1/status", limit)
            finally:
                self.assertEqual(connect.call_count, 1)
                self.assertEqual(connect.call_args.args[:2], (("192.0.2.56", 40774), 8))
                self.assertTrue(fake.sendall.call_args.args[0].startswith(b"GET /v1/status HTTP/1.1\r\n"))

    def test_direct_get_ignores_proxy_configuration(self):
        self.assertEqual(self.request(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"), "{}")

    def test_redirects_are_never_followed(self):
        for code in (301, 302, 303, 307, 308):
            raw = f"HTTP/1.1 {code} Redirect\r\nLocation: /v1/streams\r\nContent-Length: 0\r\n\r\n"
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, f"HTTP {code}"):
                self.request(raw.encode("ascii"))

    def test_http_status_length_and_size_fail_closed(self):
        cases = (
            (b"HTTP/1.1 500 Failed\r\nContent-Length: 0\r\n\r\n", "HTTP 500"),
            (b"HTTP/1.1 204 No Content\r\n\r\n", "expected HTTP 200"),
            (b"HTTP/1.1 200 OK\r\nContent-Length: 0x10\r\n\r\n", "invalid Content-Length"),
            (b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n{}", "length does not match"),
            (b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n", "exceeds 3 bytes"),
            (b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n1234", "at most 3 bytes"),
        )
        for reply, error in cases:
            with self.subTest(reply=reply), self.assertRaisesRegex(ValueError, error):
                self.request(reply, limit=3)


class InventorySelection(unittest.TestCase):
    def test_live_cli_rejects_missing_or_example_inventory_before_http(self):
        import x96_image
        for prefix, expected in (
            ([], "requires --fleet"),
            (["--fleet", str(ROOT / "board/x96max/fleet.json")], "offline tests only"),
        ):
            with (self.subTest(prefix=prefix), redirect_stderr(io.StringIO()) as stderr,
                  mock.patch("socket.create_connection", side_effect=AssertionError("network forbidden"))):
                self.assertEqual(x96_image.main([*prefix, "accept", "--unit", "unit3"]), 2)
            self.assertIn(expected, stderr.getvalue())


class RetiredEntry(unittest.TestCase):
    def test_old_invocations_refuse_before_contacting_hardware(self):
        path = ROOT / "tools/check-unit3-acceptance.py"
        for args in ([], ["--help"], ["--host", "192.0.2.56"],
                     *(["--host", "192.0.2.56", "--stage", stage]
                       for stage in ("all", "receipt", "boot", "stream", "nas"))):
            with (self.subTest(args=args), redirect_stderr(io.StringIO()) as stderr,
                  mock.patch.object(sys, "argv", [str(path), *args]),
                  mock.patch("subprocess.Popen", side_effect=AssertionError("process launch forbidden")),
                  mock.patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
                  self.assertRaises(SystemExit) as refusal):
                runpy.run_path(str(path), run_name="__main__")
            self.assertEqual(refusal.exception.code, 2)
            self.assertIn("tools/x96_image.py --fleet <local-inventory> accept --unit unit3", stderr.getvalue())


class RetiredTunerCheck(unittest.TestCase):
    def test_does_not_start_services_or_ssh(self):
        path = ROOT / "tools/wait-for-dt295.py"
        with (mock.patch.object(sys, "argv", [str(path), "--host", "192.0.2.56"]),
              mock.patch("subprocess.Popen", side_effect=AssertionError("process launch forbidden")),
              self.assertRaises(SystemExit) as refused):
            runpy.run_path(str(path), run_name="__main__")
        self.assertIn("disabled", str(refused.exception))


if __name__ == "__main__":
    unittest.main()

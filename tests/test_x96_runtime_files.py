import base64
import json
from pathlib import Path
import sys
import traceback
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import validate_fleet
from x96_runtime_files import compile_runtime_files

RELEASE = "runtime-fixture.1"
OS_ID = "0" * 64
TOKEN = "0123456789abcdef" * 4
HOST_KEYS = {"unit1": b"fixture-remote\x00\xff", "unit2": b"fixture-local\x00\xfe"}
PINS = {"unit1": "SHA256:" + "A" * 43, "unit2": "SHA256:" + "B" * 43}


def _b64(raw):
    return base64.b64encode(raw).decode("ascii")


PUBLIC_KEYS = [_b64(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00 " + bytes([byte]) * 32)
               for byte in (42, 43)]


def _fleet():
    return validate_fleet({
        "schema": 1,
        "boards": {"test-board": {"soc": "FIXTURE", "ram_mib": 64, "phy_id": "12345678",
                                  "phy_mode": "rmii", "dtb": "test-board.dtb", "dt_model": "Fixture",
                                  "vdec": "amlogic,test", "memory": [0, 64 << 20],
                                  "uboot": {"transport": "mmc", "usb_init": False, "usb_init_tftp": False}}},
        "services": {
            "sat-test": {"name": "satellite fixture", "system": "bs", "channel": "BS09_0",
                         "sid": 211, "network_id": 4, "tsid": 16528, "features": False},
            "ground-test": {"name": "terrestrial fixture", "system": "terrestrial", "channel": "17",
                            "sid": 330, "network_id": 7, "features": True},
        },
        "tuners": {
            "remote-tuner": {"usb_id": "1234:5678", "card": "remote", "cfw": False},
            "local-tuner": {"usb_id": "1234:9876", "card": "local", "cfw": True},
        },
        "nas": {"ipv4": "192.0.2.200", "manager_port": 4700},
        "units": {
            unit_id: {"board": "test-board", "aml_dt": "fixture", "hostname": f"fixture{idx}",
                      "ipv4": f"192.0.2.{10 + idx}", "port": 4010, "legacy_root": "ram",
                      "service": service, "tuner": tuner, "host_key": PINS[unit_id],
                      "mac": f"02:00:00:00:00:0{idx}", "media": {"kind": "sd", "cid": str(idx) * 32,
                      "sectors": 1024, "partition": 1, "fat_id": f"0000-000{idx}"}}
            for idx, unit_id, service, tuner in ((1, "unit1", "sat-test", "remote-tuner"),
                                               (2, "unit2", "ground-test", "local-tuner"))
        },
    })


class RuntimeFilesTests(unittest.TestCase):
    def setUp(self):
        self.fleet = _fleet()
        self.verify = Mock(side_effect=lambda key, pin: any(
            (key, pin) == (HOST_KEYS[unit], PINS[unit]) for unit in HOST_KEYS))

    def bundle(self, unit_id="unit1"):
        unit = self.fleet["units"][unit_id]
        card = {"mode": "remote", "token": TOKEN, "ipv4": "198.51.100.50", "port": 1}
        if unit_id == "unit2":
            card = {"mode": "local", "token": TOKEN}
        return {
            "schema": 2, "unit": unit_id, "release": RELEASE, "os_id": OS_ID,
            "network": {"hostname": unit["hostname"], "ipv4": unit["ipv4"],
                        "prefix": 24, "gateway": "192.0.2.1"},
            "service": unit["service"], "tuner": unit["tuner"], "card": card,
            "ssh": {"host_key_b64": _b64(HOST_KEYS[unit_id]), "authorized_keys_b64": PUBLIC_KEYS.copy()},
        }

    def policy(self, unit_id="unit1", **overrides):
        endpoint = {"ipv4": "198.51.100.50", "port": 1} if unit_id == "unit1" else None
        return dict({"schema": 1, "unit": unit_id, "release": RELEASE, "prefix": 24,
                     "gateway": "192.0.2.1", "remote_relay": endpoint}, **overrides)

    def compile(self, bundle, policy, *, unit_id="unit1", release=RELEASE, os_id=OS_ID):
        return compile_runtime_files(self.fleet, unit_id, release, os_id, json.dumps(bundle).encode("utf-8"),
                                     approved_network=policy, verify_host_key=self.verify)

    def test_remote_emits_only_fixed_files_with_canonical_bytes(self):
        document = self.bundle()
        policy = self.policy()
        files = self.compile(document, policy)
        self.assertEqual(files, {
            "network.json": b'{"gateway":"192.0.2.1","hostname":"fixture1","ipv4":"192.0.2.11","prefix":24}\n',
            "service.json": (b'{"channel":"BS09_0","features":false,"network_id":4,"service":"sat-test",'
                             b'"sid":211,"system":"bs","tsid":16528,"tuner":"remote-tuner","usb_id":"1234:5678"}\n'),
            "card.json": b'{"ipv4":"198.51.100.50","mode":"remote","port":1,"token":"' + TOKEN.encode() + b'"}\n',
            "ssh-host-key": HOST_KEYS["unit1"],
            "ssh-authorized-keys": (f"ssh-ed25519 {PUBLIC_KEYS[0]}\n"
                                    f"ssh-ed25519 {PUBLIC_KEYS[1]}\n").encode("ascii"),
        })
        self.verify.assert_called_once_with(HOST_KEYS["unit1"], PINS["unit1"])
        self.assertEqual(document, self.bundle())
        self.assertEqual(policy, self.policy())
        self.assertEqual(self.compile(dict(reversed(list(document.items()))), policy), files)

    def test_local_is_endpoint_free_and_preserves_fleet_types(self):
        files = self.compile(self.bundle("unit2"), self.policy("unit2"), unit_id="unit2")
        self.assertEqual(files["card.json"], b'{"mode":"local","token":"' + TOKEN.encode() + b'"}\n')
        self.assertEqual(files["service.json"],
                         b'{"channel":"17","features":true,"network_id":7,"service":"ground-test",'
                         b'"sid":330,"system":"terrestrial","tsid":null,"tuner":"local-tuner","usb_id":"1234:9876"}\n')
        self.assertEqual(files["ssh-host-key"], HOST_KEYS["unit2"])
        self.verify.assert_called_once_with(HOST_KEYS["unit2"], PINS["unit2"])

    def test_independent_approval_matches_each_network_and_relay_setting(self):
        for field, value in (
            ("prefix", 25), ("gateway", "192.0.2.2"), ("gateway", "192.000.2.1"),
            ("remote_relay", None), ("remote_relay", {"ipv4": "198.51.100.50", "port": 2}),
            ("remote_relay", {"ipv4": "198.51.100.51", "port": 1}),
            ("remote_relay", {"ipv4": self.fleet["nas"]["ipv4"], "port": self.fleet["nas"]["manager_port"]}),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "differs from provision"):
                self.compile(self.bundle(), self.policy(**{field: value}))
        local_with_relay = self.policy("unit2", remote_relay={"ipv4": "198.51.100.50", "port": 1})
        with self.assertRaisesRegex(ValueError, "relay mode or endpoint differs"):
            self.compile(self.bundle("unit2"), local_with_relay, unit_id="unit2")

    def test_rejects_wrong_policy_shape_and_coercible_values(self):
        class DictSubclass(dict):
            pass

        for policy in (
            None, DictSubclass(self.policy()), self.policy(schema=True), self.policy(schema=1.0),
            self.policy(schema="1"), self.policy(unit="unit2"), self.policy(release="other-release"),
            self.policy(prefix=True), self.policy(prefix="24"), self.policy(prefix=24.0),
            self.policy(gateway=3221225985), self.policy(destination="ssh-host-key"),
            self.policy(remote_relay=False), self.policy(remote_relay=["198.51.100.50", 1]),
            self.policy(remote_relay={"ipv4": "198.51.100.50", "port": True}),
            self.policy(remote_relay={"ipv4": "198.51.100.50", "port": 1.0}),
            self.policy(remote_relay={"ipv4": "198.51.100.50"}),
            self.policy(remote_relay={"ipv4": 3325256754, "port": 1}),
            self.policy(remote_relay={"ipv4": "198.51.100.50", "port": 1, "host": "example.invalid"}),
        ):
            with self.assertRaisesRegex(ValueError, "approved_network"):
                self.compile(self.bundle(), policy)
        for field in self.policy():
            missing = self.policy()
            del missing[field]
            with self.subTest(missing=field), self.assertRaisesRegex(ValueError, "wrong fields"):
                self.compile(self.bundle(), missing)
        self.verify.assert_not_called()

    def test_valid_provision_is_required_including_identity_and_key(self):
        for field, value in (("schema", 1), ("unit", "unit2"), ("release", "old-runtime"),
                             ("os_id", "1" * 64), ("service", "ground-test"), ("tuner", "local-tuner"),
                             ("files", {"../arbitrary-path": "not-allowed"})):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.compile(dict(self.bundle(), **{field: value}), self.policy())
        self.verify.assert_not_called()
        doc = self.bundle()
        doc["ssh"]["host_key_b64"] = _b64(HOST_KEYS["unit2"])
        with self.assertRaisesRegex(ValueError, "host key verification failed"):
            self.compile(doc, self.policy())
        doc["ssh"]["authorized_keys_b64"] = [f"ssh-ed25519 {PUBLIC_KEYS[0]} comment"]
        with self.assertRaisesRegex(ValueError, "authorized_keys_b64"):
            self.compile(doc, self.policy())

    def test_errors_do_not_echo_secret_or_approval_values(self):
        marker = "fixture-private-marker"
        for policy, verifier_error, reason in (
            (self.policy(gateway=marker), None, "prefix or gateway differs"),
            (self.policy(**{marker: TOKEN}), None, "wrong fields"),
            (self.policy(), ValueError(f"{marker} {TOKEN} {PINS['unit1']}"), "host key verification failed"),
        ):
            if verifier_error is not None:
                self.verify.side_effect = verifier_error
            with self.assertRaisesRegex(ValueError, reason) as caught:
                self.compile(self.bundle(), policy)
            error = caught.exception
            self.assertIsNone(error.__context__)
            self.assertIsNone(error.__cause__)
            rendered = "".join(traceback.format_exception(type(error), error, error.__traceback__))
            for value in (marker, TOKEN, PINS["unit1"], _b64(HOST_KEYS["unit1"])):
                self.assertNotIn(value, rendered)


if __name__ == "__main__":
    unittest.main()

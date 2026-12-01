"""Exercise exact signed bytes with an RFC 8032 public test key only."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from test_x96_operation_record import APPROVAL_ID, NOW, PINS, _fleet
from x96_boot_keys import PRIVATE_DER
from x96_signed_approval_fixture import APPROVAL_DOMAIN, check_signed_operation_fixture

# RFC 8032 test vector 1; public test data, never an operational key.
SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
PUBLIC = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")


def pin(raw):
    return hashlib.sha256(raw).hexdigest()


def _test_openssl_path():
    for path in ("/opt/homebrew/opt/openssl@3/bin/openssl", "/usr/bin/openssl", "/usr/local/bin/openssl"):
        if not Path(path).is_file():
            continue
        result = subprocess.run([path, "version"], check=True, capture_output=True, timeout=5)
        if result.stdout.startswith((b"OpenSSL 3.", b"OpenSSL 4.")):
            return path
    return None


OPENSSL = _test_openssl_path()


@unittest.skipUnless(OPENSSL, "requires OpenSSL 3/4 Ed25519 in an expected test path")
class SignedFixtureTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.ledger = self.path / "ledger"
        self.ledger.mkdir(mode=0o700)
        self.fd = os.open(self.ledger, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)
        self.fleet = _fleet()
        self.spare = dict(self.fleet["units"]["unit1"]["media"], cid="a" * 32, fat_id="FA00-4455")
        self.record = dict(schema=1, approval_id=APPROVAL_ID, unit="unit1", release="test-release",
                           action="write", registered_spare=self.spare, **PINS,
                           approved_utc="2030-01-03T04:00:00Z", expires_utc="2030-01-03T04:30:00Z")
        self.raw = json.dumps(self.record, sort_keys=True).encode()
        self.private = self.path / "rfc8032-test-seed.der"
        self.private.write_bytes(PRIVATE_DER + SEED)

    def sign(self, raw, prefix=APPROVAL_DOMAIN):
        message = self.path / "test-message"
        message.write_bytes(prefix + raw)
        return subprocess.run([OPENSSL, "pkeyutl", "-sign", "-rawin", "-inkey", str(self.private),
                               "-keyform", "DER", "-in", str(message)],
                              capture_output=True, check=True, timeout=5).stdout

    def check(self, raw=None, **overrides):
        raw = self.raw if raw is None else raw
        values = dict(fleet=self.fleet, unit_id="unit1", release="test-release", action="write",
                      registered_spare=self.spare, **PINS, now=NOW, raw=raw, independent_pin=pin(raw),
                      signer_key=PUBLIC, signer_key_sha256=pin(PUBLIC), openssl_path=OPENSSL, ledger_fd=self.fd)
        if "signature" not in overrides:
            values["signature"] = self.sign(raw)
        return check_signed_operation_fixture(**(values | overrides))

    def test_actual_signature_reserves_once_and_returns_no_permission(self):
        result = self.check()
        self.assertTrue(result["signature_matches"])
        self.assertTrue(result["fixture_id_reserved"])
        for field in ("write_authorized", "boot_authorized", "promote_authorized"):
            self.assertFalse(result[field])
        self.assertEqual(len(list(self.ledger.iterdir())), 1)
        new_action = json.dumps(dict(self.record, action="promote")).encode()
        with self.assertRaises(FileExistsError):
            self.check(raw=new_action, action="promote")

    def test_check_only_does_not_reserve_even_when_repeated(self):
        for _ in range(2):
            self.assertFalse(self.check(ledger_fd=None)["fixture_id_reserved"])
        self.assertFalse(list(self.ledger.iterdir()))

    def test_same_json_different_bytes_and_wrong_domain_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "verification failed"):
            self.check(raw=self.raw + b"\n", signature=self.sign(self.raw))
        with self.assertRaisesRegex(ValueError, "verification failed"):
            self.check(signature=self.sign(self.raw, prefix=b""))
        self.assertFalse(list(self.ledger.iterdir()))
        self.assertTrue(self.check()["fixture_id_reserved"])

    def test_key_substitution_and_ill_shaped_signature_cannot_spend_nonce(self):
        with self.assertRaisesRegex(ValueError, "differs from the independent"):
            self.check(signer_key_sha256="f" * 64)
        with self.assertRaisesRegex(ValueError, "differs from the independent"):
            self.check(signer_key=b"y" * 32)
        with self.assertRaisesRegex(ValueError, "signature bytes"):
            self.check(signature=b"x" * 63)
        with self.assertRaisesRegex(ValueError, "absolute OpenSSL"):
            self.check(openssl_path="openssl")
        self.assertFalse(list(self.ledger.iterdir()))

    def test_valid_signature_does_not_supersede_target_or_evidence(self):
        for options in ({"unit_id": "unit3"}, {"action": "trial-boot"}, {"evidence_sha256": "f" * 64}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.check(**options)
        self.assertFalse(list(self.ledger.iterdir()))


if __name__ == "__main__":
    unittest.main()

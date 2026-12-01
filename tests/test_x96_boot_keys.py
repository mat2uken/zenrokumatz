import base64
import hashlib
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_boot_keys import DROPBEAR_PREFIX, SSH_PUBLIC_PREFIX, verify_dropbear_host_key

# RFC 8032 §7.1 test vector 1; not an appliance key.
SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
PUBLIC = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
FINGERPRINT = ("SHA256:" + base64.b64encode(hashlib.sha256(SSH_PUBLIC_PREFIX + PUBLIC).digest())
               .decode("ascii").rstrip("="))
BLOB = DROPBEAR_PREFIX + SEED + PUBLIC
OPENSSL = Path(shutil.which("openssl") or "/not-installed/openssl").absolute()


class HostKeyTest(unittest.TestCase):
    def test_real_secret_public_consistency_with_rfc_test_vector(self):
        self.assertTrue(verify_dropbear_host_key(BLOB, FINGERPRINT, openssl_path=OPENSSL))
        self.assertFalse(verify_dropbear_host_key(DROPBEAR_PREFIX + bytes(32) + PUBLIC, FINGERPRINT, openssl_path=OPENSSL))

    @patch("x96_boot_keys.subprocess.run")
    def test_wrong_pin_wrong_format_and_trailing_bytes_do_not_invoke_openssl(self, run):
        for blob, pin in ((BLOB, "SHA256:unknown"), (BLOB + bytes(1), FINGERPRINT),
                          (SEED + PUBLIC, FINGERPRINT)):
            with self.subTest(size=len(blob)):
                self.assertFalse(verify_dropbear_host_key(blob, pin, openssl_path=OPENSSL))
        run.assert_not_called()

    @patch("x96_boot_keys.subprocess.run")
    def test_not_an_absolute_path_never_launches_ambient_verifier(self, run):
        with self.assertRaisesRegex(ValueError, "trusted absolute OpenSSL path"):
            verify_dropbear_host_key(BLOB, FINGERPRINT, openssl_path="openssl")
        run.assert_not_called()

    def test_unavailable_verifier_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "OpenSSL Ed25519 host-key verification was unavailable"):
            verify_dropbear_host_key(BLOB, FINGERPRINT, openssl_path="/not-installed/openssl")


if __name__ == "__main__":
    unittest.main()

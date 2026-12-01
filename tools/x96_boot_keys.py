"""Host-only verifier for native Dropbear Ed25519 private key blobs."""
import base64
import hashlib
import hmac
from pathlib import Path
import subprocess

# Dropbear 2026.94 src/ed25519.c: buf_put_ed25519_priv_key writes
# SSH string ssh-ed25519, u32(64), 32-byte seed, then 32-byte public key.
SSH_ED25519 = bytes.fromhex("0000000b") + b"ssh-ed25519"
DROPBEAR_PREFIX = SSH_ED25519 + bytes.fromhex("00000040")
SSH_PUBLIC_PREFIX = SSH_ED25519 + bytes.fromhex("00000020")
# RFC 8410: DER wrappers for an Ed25519 seed and the raw public key.
PRIVATE_DER = bytes.fromhex("302e020100300506032b657004220420")
PUBLIC_DER = bytes.fromhex("302a300506032b6570032100")


def verify_dropbear_host_key(blob, fingerprint, *, openssl_path):
    if len(blob) != len(DROPBEAR_PREFIX) + 64 or not blob.startswith(DROPBEAR_PREFIX):
        return False
    seed = blob[len(DROPBEAR_PREFIX):-32]
    public = blob[-32:]
    key_hash = hashlib.sha256(SSH_PUBLIC_PREFIX + public).digest()
    pinned = "SHA256:" + base64.b64encode(key_hash).decode("ascii").rstrip("=")
    if not hmac.compare_digest(pinned, fingerprint):
        return False
    openssl = Path(openssl_path)
    if not openssl.is_absolute():
        raise ValueError("a trusted absolute OpenSSL path is required")
    try:
        verified = subprocess.run([str(openssl.resolve(strict=True)), "pkey", "-inform", "DER",
                                   "-pubout", "-outform", "DER"],
                                  input=PRIVATE_DER + seed, capture_output=True, check=False, timeout=5,
                                  env={"LC_ALL": "C", "OPENSSL_CONF": "/dev/null"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("OpenSSL Ed25519 host-key verification was unavailable") from exc
    if verified.returncode != 0:
        raise ValueError("OpenSSL could not derive the Ed25519 public key")
    return hmac.compare_digest(verified.stdout, PUBLIC_DER + public)

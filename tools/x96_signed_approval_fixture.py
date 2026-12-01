"""Verify detached Ed25519 operation records and optionally reserve a fixture ID."""
import hashlib
from pathlib import Path
import subprocess
import tempfile

from x96_artifacts import SHA
from x96_boot_keys import PUBLIC_DER
from x96_fleet import match
from x96_operation_record import _check_operation_record

# Versioned message domain, separate from SSH keys and other signed records.
APPROVAL_DOMAIN = b"x96max-operation-approval-fixture-v1\x00"


def check_signed_operation_fixture(fleet, unit_id, release, action, *, signer_key, signer_key_sha256,
                                   signature, openssl_path, ledger_fd=None, **context):
    """Check caller-pinned facts and authorize *nothing*; no device I/O.

    The signature (64 raw bytes) covers APPROVAL_DOMAIN followed by the
    exact record bytes, using a separately assigned/pinned 32-byte Ed25519
    public key. Supply the same keyword facts as check_operation_record. The
    caller supplies both that fixture clock and all independent evidence.
    A key fingerprint does not decide who is allowed to approve an operation.

    When supplied, ledger_fd names an owner-controlled test directory. The
    reservation follows signature verification; never use this as a genuine
    consumption record or infer authority to act from its result.
    """
    approval_id = _check_operation_record(fleet, unit_id, release, action, **context)
    match(signer_key_sha256, SHA, "independent signer public-key SHA-256")
    if type(signer_key) is not bytes or len(signer_key) != 32 or not any(signer_key):
        raise ValueError("approval fixture: expected raw Ed25519 public key bytes")
    if hashlib.sha256(signer_key).hexdigest() != signer_key_sha256:
        raise ValueError("approval fixture: public key differs from the independent SHA-256")
    if type(signature) is not bytes or len(signature) != 64:
        raise ValueError("approval fixture: expected raw Ed25519 signature bytes")
    _check_signature(openssl_path, signer_key, signature, context["raw"])
    if ledger_fd is not None:
        from x96_approval_fixture_ledger import consume_fixture_id

        consume_fixture_id(ledger_fd, approval_id)
    return {"record_matches": True, "signature_matches": True, "fixture_id_reserved": ledger_fd is not None,
            "write_authorized": False, "boot_authorized": False, "promote_authorized": False,
            "scope": "offline fixture only; caller owns key assignment, clock, evidence and nonce ledger"}


def _check_signature(openssl_path, signer_key, signature, raw):
    openssl = Path(openssl_path)
    if not openssl.is_absolute():
        raise ValueError("a trusted absolute OpenSSL path is required")
    try:
        binary = str(openssl.resolve(strict=True))
        # Ed25519 verification is single-shot; give OpenSSL bounded, private
        # regular files instead of the source paths or a streaming stdin.
        with tempfile.TemporaryDirectory(prefix="x96-signature-") as folder:
            private = Path(folder)
            key, sig, message = (private / name for name in ("pub", "sig", "message"))
            key.write_bytes(PUBLIC_DER + signer_key)
            sig.write_bytes(signature)
            message.write_bytes(APPROVAL_DOMAIN + raw)
            checked = subprocess.run([binary, "pkeyutl", "-verify", "-pubin", "-keyform", "DER",
                                      "-inkey", str(key), "-sigfile", str(sig), "-rawin", "-in", str(message)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     check=False, timeout=5, env={"LC_ALL": "C", "OPENSSL_CONF": "/dev/null"})
    except (OSError, RuntimeError, subprocess.SubprocessError):
        raise ValueError("approval fixture: Ed25519 verification unavailable") from None
    if checked.returncode != 0:
        # Invalid signature, unsupported verifier or malformed key: never pass.
        raise ValueError("approval fixture: Ed25519 verification failed")

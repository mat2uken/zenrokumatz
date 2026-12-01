import base64
import hashlib
import json
from pathlib import Path
import sys
import traceback
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_provision import MAX_DOCUMENT_BYTES, validate_provision

RELEASE = "offline-fixture.2"
OS_ID = "0" * 64
FAKE_TOKEN = "0123456789abcdef" * 4
FAKE_PUBLIC_WIRE = (b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
                    + bytes(range(32)))
PROFILES = {
    "unit1": ("fixture1", "192.0.2.11", "service-one", "remote-tuner"),
    "unit2": ("fixture2", "192.0.2.12", "service-two", "local-tuner"),
    "unit3": ("fixture3", "192.0.2.13", "service-three", "local-tuner"),
}


def b64(value):
    return base64.b64encode(value).decode("ascii")


def fake_host_key(unit_id):
    return f"not-a-key-fixture-for-{unit_id}".encode("ascii")


def fake_pin(unit_id):
    return "SHA256:" + b64(hashlib.sha256(fake_host_key(unit_id)).digest()).rstrip("=")


def encode(document):
    return json.dumps(document, separators=(",", ":")).encode("utf-8")


class ProvisionContract(unittest.TestCase):
    def setUp(self):
        # Fake projection of the trusted fleet; unrelated hardware is not under test.
        self.fleet = {
            "units": {unit_id: dict(zip(("hostname", "ipv4", "service", "tuner"), row),
                                   host_key=fake_pin(unit_id)) for unit_id, row in PROFILES.items()},
            "tuners": {"remote-tuner": {"card": "remote"}, "local-tuner": {"card": "local"}},
        }
        self.verifier = Mock(side_effect=lambda key, pin: any(
            key == fake_host_key(unit_id) and pin == fake_pin(unit_id) for unit_id in PROFILES))

    def bundle(self, unit_id="unit1"):
        hostname, ipv4, service, tuner = PROFILES[unit_id]
        card = {"mode": self.fleet["tuners"][tuner]["card"], "token": FAKE_TOKEN}
        if card["mode"] == "remote":
            card.update(ipv4="192.0.2.101", port=9999)
        return {"schema": 2, "unit": unit_id, "release": RELEASE, "os_id": OS_ID,
                "network": {"hostname": hostname, "ipv4": ipv4, "prefix": 24, "gateway": "192.0.2.1"},
                "service": service, "tuner": tuner, "card": card,
                "ssh": {"host_key_b64": b64(fake_host_key(unit_id)),
                        "authorized_keys_b64": [b64(FAKE_PUBLIC_WIRE)]}}

    def validate(self, document, unit_id="unit1", release=RELEASE, os_id=OS_ID):
        return validate_provision(self.fleet, unit_id, release, os_id, document,
                                  verify_host_key=self.verifier)

    def test_three_separately_bound_machines_in_both_card_modes(self):
        for unit_id in PROFILES:
            with self.subTest(unit_id=unit_id):
                document = self.bundle(unit_id)
                self.assertEqual(self.validate(encode(document), unit_id), document)
                self.verifier.assert_called_with(fake_host_key(unit_id), fake_pin(unit_id))
        self.assertEqual(self.verifier.call_count, 3)

    def test_expected_unit_release_and_os_id_do_not_come_from_bundle(self):
        document = self.bundle()
        for unit_id, release, os_id in (("unit2", RELEASE, OS_ID), ("unit9", RELEASE, OS_ID),
                                        ("unit1", "different-release", OS_ID),
                                        ("unit1", RELEASE, "1" * 64),
                                        ("unit1", RELEASE, "unverified")):
            with self.subTest(unit=unit_id, release=release, os_id=os_id), self.assertRaises(ValueError):
                self.validate(encode(document), unit_id, release, os_id)
        self.verifier.assert_not_called()

    def test_wrong_inventory_identity_is_rejected_before_key_verification(self):
        alterations = [(None, "service", "service-two"), (None, "tuner", "local-tuner"),
                       ("network", "ipv4", "192.0.2.12"), ("network", "hostname", "fixture2"),
                       ("card", "mode", "local")]
        for group, field, value in alterations:
            with self.subTest(field=field), self.assertRaises(ValueError):
                document = self.bundle()
                (document if group is None else document[group])[field] = value
                self.validate(encode(document))
        self.verifier.assert_not_called()

    def test_exact_fields_never_allow_old_decryption_or_arbitrary_writes(self):
        for group in (None, "network", "card", "ssh"):
            for writing in (False, True):
                with self.subTest(group=group, writing=writing), self.assertRaises(ValueError):
                    document = self.bundle()
                    target = document if group is None else document[group]
                    if writing:
                        target["decrypt_mode" if group is None else "command"] = "fixture-unsafe-value"
                    else:
                        del target[next(iter(target))]
                    self.validate(encode(document))
        document = self.bundle("unit2")
        document["card"].update(ipv4="192.0.2.101", port=9999)
        with self.assertRaisesRegex(ValueError, "card: wrong fields"):
            self.validate(encode(document), "unit2")
        document = self.bundle()
        del document["card"]["port"]
        with self.assertRaisesRegex(ValueError, "card: wrong fields"):
            self.validate(encode(document))
        self.verifier.assert_not_called()

    def test_public_lab_bundle_and_schema_one_are_not_a_fallback(self):
        public = {"schema": 1, "unit": "unit1", "release": RELEASE, "os_id": OS_ID,
                  "hostname": "fixture1", "ipv4": "192.0.2.11", "service": "service-one",
                  "purpose": "lab-only; no private identity"}
        for document in (public, dict(self.bundle(), schema=1)):
            with self.assertRaises(ValueError):
                self.validate(encode(document))
        self.verifier.assert_not_called()

    def test_raw_parser_rejects_invalid_encodings_duplicates_and_non_integer_numbers(self):
        valid = encode(self.bundle())
        for raw in (None, valid.decode(), bytearray(valid), b"", b"\xff", b"\xef\xbb\xbf" + valid,
                    valid + b"{}", b"[]", b"null", b"[]" * MAX_DOCUMENT_BYTES,
                    b"[" * 3000 + b"]" * 3000,
                    valid.replace(b'"schema":2', b'"schema":2,"schema":2'),
                    valid.replace(b'"prefix":24', b'"prefix":24,"pr\\u0065fix":24'),
                    valid.replace(b'"prefix":24', b'"prefix":NaN'),
                    valid.replace(b'"prefix":24', b'"prefix":1e10000'),
                    valid.replace(b'"prefix":24', b'"prefix":999999999')):
            with self.assertRaises(ValueError):
                self.validate(raw)
        self.verifier.assert_not_called()

    def test_network_card_and_discriminator_bounds_reject_bad_types_and_values(self):
        for group, field, values in (
            (None, "schema", (None, True, "2", 2.0)),
            (None, "unit", ([], {"unit": "unit1"})),
            ("network", "hostname", ([], "a" * 64, "fixture1-")),
            ("network", "ipv4", (3221225995, "192.000.2.11", "192.0.2.256")),
            ("network", "prefix", (False, "24", 0, 31)),
            ("network", "gateway", (None, "127.0.0.1", "192.0.2.0", "192.0.2.255",
                                    "192.0.2.11", "192.0.3.1")),
            ("card", "ipv4", ([], "192.0.2.101/24", "relay.invalid", "192.0.2.11", "239.0.0.1")),
            ("card", "port", (True, "9999", 0, 65536)),
            ("card", "token", (None, 42, FAKE_TOKEN[:-1], FAKE_TOKEN.upper(), FAKE_TOKEN + "\n")),
        ):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    document = self.bundle()
                    (document if group is None else document[group])[field] = value
                    self.validate(encode(document))
        self.verifier.assert_not_called()

    def test_base64_and_public_wire_format_must_be_well_formed_and_bounded(self):
        public = b64(FAKE_PUBLIC_WIRE)
        bad_values = {
            "host_key_b64": (None, "", "!!!!", "YR==", "AAAA\n", b64(b"x" * 4097)),
            "authorized_keys_b64": (public, [], [public] * 17, [public, public], [False],
                                    [b64(FAKE_PUBLIC_WIRE[:-1])],
                                    [b64(b"!" + FAKE_PUBLIC_WIRE[1:])],
                                    ["ssh-ed25519 " + public + " comment"]),
        }
        for field, values in bad_values.items():
            for value in values:
                with self.subTest(field=field), self.assertRaises(ValueError):
                    document = self.bundle()
                    document["ssh"][field] = value
                    self.validate(encode(document))
        self.verifier.assert_not_called()

    def test_absent_broken_and_non_boolean_verifiers_fail_closed(self):
        document = encode(self.bundle())
        with self.assertRaisesRegex(ValueError, "host key verifier required"):
            validate_provision(self.fleet, "unit1", RELEASE, OS_ID, document)
        for result in (False, "verified", 1, None):
            self.verifier.side_effect = None
            self.verifier.return_value = result
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "host key verification failed"):
                self.validate(document)

    def test_host_key_from_another_unit_or_damaged_bytes_do_not_match_trusted_pin(self):
        for key in (fake_host_key("unit2"), fake_host_key("unit1")[:-1]):
            document = self.bundle()
            document["ssh"]["host_key_b64"] = b64(key)
            with self.assertRaisesRegex(ValueError, "host key verification failed"):
                self.validate(encode(document))
            self.verifier.assert_called_with(key, fake_pin("unit1"))

    def test_invalid_documents_do_not_expose_values_or_chain_sensitive_exceptions(self):
        secret = "fixture-private-marker"
        self.verifier.side_effect = ValueError(secret)
        malformed = b'{"' + secret.encode() + b'":"' + FAKE_TOKEN.encode() + b'"'
        duplicate = malformed + b',"' + secret.encode() + b'":0}'
        unknown = encode(dict(self.bundle(), **{secret: FAKE_TOKEN}))
        for raw in (malformed, duplicate, unknown, encode(self.bundle())):
            with self.assertRaises(ValueError) as caught:
                self.validate(raw)
            exc = caught.exception
            self.assertIsNone(exc.__context__)
            self.assertIsNone(exc.__cause__)
            rendered = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            self.assertNotIn(secret, rendered)
            self.assertNotIn(FAKE_TOKEN, rendered)
            self.assertNotIn(b64(fake_host_key("unit1")), rendered)


if __name__ == "__main__":
    unittest.main()

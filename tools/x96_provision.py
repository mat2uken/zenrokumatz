"""Validate the private schema-2 X96 provisioning document, in memory only.

The caller must authenticate the input bytes and supply independently trusted
expected IDs and a validated fleet. Schema 1 (public lab) is not a fallback.
No decryption, key generation, endpoint probing, or file writes happen here.
"""
import base64
import ipaddress
import json
import re

from x96_fleet import fields, get_unit, match, number

MAX_DOCUMENT_BYTES = 64 * 1024
MAX_HOST_KEY_BYTES = 4096
MAX_AUTHORIZED_KEYS = 16
HOSTNAME = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
RELEASE = r"[a-z0-9][a-z0-9.-]{0,63}"  # Same identifier as the release manifest.
OS_ID = r"[0-9a-f]{64}"
CARD_TOKEN = r"[0-9a-f]{64}"
ED25519_PUBLIC_HEADER = b"\0\0\0\x0bssh-ed25519\0\0\0\x20"
ED25519_PUBLIC_BYTES = len(ED25519_PUBLIC_HEADER) + 32


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("provision: duplicate JSON field")
        result[key] = value
    return result


def _parse_int(token):
    if len(token) > 6:  # All numeric fields are bounded to 65535 or less.
        raise ValueError("provision: JSON integer out of bounds")
    return int(token)


def _reject_number(_):
    raise ValueError("provision: only JSON integers are allowed")


def _decode(raw):
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_DOCUMENT_BYTES:
        raise ValueError("provision: expected bounded UTF-8 JSON bytes")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys,
                          parse_int=_parse_int, parse_float=_reject_number,
                          parse_constant=_reject_number)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        pass
    # Decoder errors may carry the whole untrusted document. Do not chain them.
    raise ValueError("provision: invalid UTF-8 or JSON")


def _ipv4(value, label):
    match(value, r"[0-9]{1,3}(?:\.[0-9]{1,3}){3}", label)
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        address = None
    if (address is None or str(address) != value or address.is_multicast
            or address.is_loopback or address.is_link_local or address.is_reserved
            or int(address) >> 24 == 0):
        raise ValueError(f"{label}: expected usable unicast IPv4")
    return address


def _network(value, unit):
    fields(value, ("hostname", "ipv4", "prefix", "gateway"), "network")
    match(value["hostname"], HOSTNAME, "network.hostname")
    address = _ipv4(value["ipv4"], "network.ipv4")
    if value["hostname"] != unit["hostname"] or value["ipv4"] != unit["ipv4"]:
        raise ValueError("network: host identity differs from the inventory")
    prefix = number(value["prefix"], 1, 30, "network.prefix")
    gateway = _ipv4(value["gateway"], "network.gateway")
    subnet = ipaddress.IPv4Network((address, prefix), strict=False)
    if (gateway not in subnet or address == gateway
            or {address, gateway} & {subnet.network_address, subnet.broadcast_address}):
        raise ValueError("network: invalid host or gateway for the prefix")
    return subnet


def _card(value, expected_mode, unit_address, subnet):
    if expected_mode not in ("local", "remote"):
        raise ValueError("card: unsupported inventory mode")
    required = ("mode", "token") + (("ipv4", "port") if expected_mode == "remote" else ())
    fields(value, required, "card")
    if value["mode"] != expected_mode:
        raise ValueError("card.mode: differs from the inventory")
    match(value["token"], CARD_TOKEN, "card.token")
    if expected_mode == "remote":
        endpoint = _ipv4(value["ipv4"], "card.ipv4")
        if str(endpoint) == unit_address or endpoint in (subnet.network_address, subnet.broadcast_address):
            raise ValueError("card.ipv4: invalid endpoint")
        number(value["port"], 1, 65535, "card.port")


def _base64(value, label, low, high):
    if not isinstance(value, str) or not 4 <= len(value) <= 4 * ((high + 2) // 3):
        raise ValueError(f"{label}: expected bounded canonical base64")
    try:
        decoded = base64.b64decode(value, validate=True)
    except ValueError:
        decoded = b""
    if not low <= len(decoded) <= high or base64.b64encode(decoded).decode("ascii") != value:
        raise ValueError(f"{label}: expected bounded canonical base64")
    return decoded


def _ssh(value, pin, verify_host_key):
    fields(value, ("host_key_b64", "authorized_keys_b64"), "ssh")
    host_key = _base64(value["host_key_b64"], "ssh.host_key_b64", 1, MAX_HOST_KEY_BYTES)
    authorized_keys = value["authorized_keys_b64"]
    label = "ssh.authorized_keys_b64"
    if not isinstance(authorized_keys, list) or not 1 <= len(authorized_keys) <= MAX_AUTHORIZED_KEYS:
        raise ValueError(f"{label}: expected a bounded nonempty list")
    seen = set()
    for entry in authorized_keys:
        blob = _base64(entry, label, ED25519_PUBLIC_BYTES, ED25519_PUBLIC_BYTES)
        if not blob.startswith(ED25519_PUBLIC_HEADER) or blob in seen:
            raise ValueError(f"{label}: malformed or duplicate Ed25519 public key")
        seen.add(blob)
    if not callable(verify_host_key):
        raise ValueError("ssh.host_key_b64: host key verifier required")
    try:
        verified = verify_host_key(host_key, pin)
    except Exception:
        verified = False  # Callback errors may contain secrets; never propagate them.
    if verified is not True:
        raise ValueError("ssh.host_key_b64: host key verification failed")


def validate_provision(fleet, unit_id, release, os_id, raw: bytes, *, verify_host_key=None) -> dict:
    """Return the exact validated schema-2 dict. Treat the result as secret.

    ``verify_host_key(private_bytes, expected_fingerprint)`` must return True
    only for a well-formed native Dropbear Ed25519 private key with matching
    private/public material and the pinned public fingerprint. The verifier
    is trusted and must not log credentials or access a target. No verifier
    means rejection. Authorized keys are canonical base64 of SSH Ed25519 wire
    public-key blobs, checked for structure, not ownership or key usability.

    Fleet binds hostname, unit IPv4, service ref, tuner ref and card mode;
    it does not register prefixes, gateways or remote relay destinations.
    An activation gate must independently register and check those network
    settings before use; successful validation is not permission to connect.
    """
    unit = get_unit(fleet, unit_id)
    match(release, RELEASE, "expected release")
    match(os_id, OS_ID, "expected OS ID")
    data = fields(_decode(raw), ("schema", "unit", "release", "os_id", "network",
                                "service", "tuner", "card", "ssh"), "provision")
    number(data["schema"], 2, 2, "provision.schema")
    for field, expected in (("unit", unit_id), ("release", release), ("os_id", os_id),
                            ("service", unit["service"]), ("tuner", unit["tuner"])):
        if data[field] != expected:
            raise ValueError(f"provision.{field}: differs from expected value")
    subnet = _network(data["network"], unit)
    mode = fleet["tuners"][unit["tuner"]]["card"]
    _card(data["card"], mode, unit["ipv4"], subnet)
    _ssh(data["ssh"], unit["host_key"], verify_host_key)
    return data

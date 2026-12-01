"""Compile the fixed, private X96 runtime files without activating anything."""
import base64
import json

from x96_fleet import number
from x96_provision import validate_provision


def _approved_fields(value, names, label):
    if type(value) is not dict or any(type(key) is not str for key in value) or value.keys() != names:
        raise ValueError(f"{label}: wrong fields")


def _network_approval(policy, unit_id, release):
    label = "approved_network"
    _approved_fields(policy, {"schema", "unit", "release", "prefix", "gateway", "remote_relay"}, label)
    number(policy["schema"], 1, 1, f"{label}.schema")
    for field, expected in (("unit", unit_id), ("release", release)):
        if type(policy[field]) is not str or policy[field] != expected:
            raise ValueError(f"{label}.{field}: differs from expected value")
    prefix = number(policy["prefix"], 1, 30, f"{label}.prefix")
    gateway = policy["gateway"]
    if type(gateway) is not str:
        raise ValueError(f"{label}.gateway: expected an IPv4 string")
    relay = policy["remote_relay"]
    endpoint = None
    if relay is not None:
        _approved_fields(relay, {"ipv4", "port"}, f"{label}.remote_relay")
        if type(relay["ipv4"]) is not str:
            raise ValueError(f"{label}.remote_relay.ipv4: expected an IPv4 string")
        endpoint = (relay["ipv4"], number(relay["port"], 1, 65535, f"{label}.remote_relay.port"))
    return prefix, gateway, endpoint


def _json_bytes(record):
    return (json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                       allow_nan=False) + "\n").encode("utf-8")


def compile_runtime_files(fleet, unit_id, release, os_id, raw: bytes, *,
                          approved_network: dict, verify_host_key) -> dict[str, bytes]:
    """Return only the five fixed runtime basenames and their bytes.

    The caller supplies a validated fleet, authenticated provisioning bytes,
    expected IDs, and a network policy approved independently of the bundle.
    The trusted host-key verifier has the same offline-only contract as
    ``validate_provision``; it must neither log secrets nor contact a target.

    All returned data is sensitive and caller-owned. If separately authorized
    to write it, the caller must keep it private (owner-only, mode 0600).
    This function neither writes files nor grants permission to boot, enable
    networking, or start services.
    """
    if any(type(expected) is not str for expected in (unit_id, release, os_id)):
        raise ValueError("runtime files: expected string unit, release and OS ID")
    prefix, gateway, endpoint = _network_approval(approved_network, unit_id, release)
    document = validate_provision(fleet, unit_id, release, os_id, raw, verify_host_key=verify_host_key)
    network, card, ssh = (document[name] for name in ("network", "card", "ssh"))
    # Exact comparison with the validated provision also requires canonical,
    # usable IPv4 for approval values; no subnet or NAS-derived defaults.
    if (prefix, gateway) != (network["prefix"], network["gateway"]):
        raise ValueError("approved_network: prefix or gateway differs from provision")
    provision_endpoint = None if card["mode"] == "local" else (card["ipv4"], card["port"])
    if endpoint != provision_endpoint:
        raise ValueError("approved_network: relay mode or endpoint differs from provision")

    card_config = {"mode": card["mode"], "token": card["token"]}
    if endpoint is not None:
        card_config.update(ipv4=endpoint[0], port=endpoint[1])
    service_id, tuner_id = document["service"], document["tuner"]
    service = fleet["services"][service_id]
    return {
        "network.json": _json_bytes({"hostname": network["hostname"], "ipv4": network["ipv4"],
                                     "prefix": prefix, "gateway": gateway}),
        "service.json": _json_bytes({
            "service": service_id,
            "tuner": tuner_id,
            "usb_id": fleet["tuners"][tuner_id]["usb_id"],
            "system": service["system"],
            "channel": service["channel"],
            "sid": service["sid"],
            "network_id": service["network_id"],
            "tsid": service.get("tsid"),
            "features": service["features"],
        }),
        "card.json": _json_bytes(card_config),
        "ssh-host-key": base64.b64decode(ssh["host_key_b64"], validate=True),
        "ssh-authorized-keys": b"".join(b"ssh-ed25519 " + key.encode("ascii") + b"\n"
                                        for key in ssh["authorized_keys_b64"]),
    }

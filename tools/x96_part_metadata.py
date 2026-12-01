"""Validate pinned NAS part metadata in memory, without inspecting media."""
import hashlib
import json
import math

from x96_artifacts import SHA
from x96_fleet import get_unit, match, number, validate_fleet


_MAX_BYTES = 1 << 20
_MAX_EVENT_ID = (1 << 16) - 1


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("non-finite number")


def _finite_float(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def _decode(raw):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys,
                          parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        pass
    # Decoder exceptions can retain the input, including titles and paths.
    raise ValueError("part metadata: malformed UTF-8 JSON or duplicate field")


def _object(value, label):
    if type(value) is not dict:
        raise ValueError(f"{label}: expected object")
    return value


def _expect_int(row, key, expected, label):
    value = row.get(key)
    if type(value) is not int or value != expected:
        raise ValueError(f"{label}.{key}: expected matching integer")


def _expected_service(fleet, unit_id):
    try:
        unit = get_unit(validate_fleet(fleet), unit_id)
    except ValueError:
        pass
    else:
        return fleet["services"][unit["service"]]
    raise ValueError("part metadata: invalid fleet or target unit")


def check_part_metadata(fleet, unit_id, raw: bytes, *, sidecar_sha256, expected_event_id) -> dict:
    """Compare a schema-1 NAS sidecar to the fleet and independently saved EIT.

    The caller supplies the complete fleet, an independently pinned SHA-256 of
    the exact sidecar bytes, and the positive 16-bit event ID from a separate
    EIT fixture for this part. The pin does not prove provenance. A match
    verifies the sidecar's stated completeness, absence of reported fragment
    gaps and station/event identity, not physical source, actual coverage, media
    linkage, A/V integrity or CM results. No I/O is performed. A mismatch or
    malformed input raises ValueError without echoing sidecar content.
    """
    match(sidecar_sha256, SHA, "independent sidecar SHA-256")
    if type(raw) is not bytes or not 1 <= len(raw) <= _MAX_BYTES:
        raise ValueError("part metadata: expected bounded UTF-8 JSON bytes")
    if hashlib.sha256(raw).hexdigest() != sidecar_sha256:
        raise ValueError("part metadata: independent SHA-256 mismatch")
    event_id = number(expected_event_id, 1, _MAX_EVENT_ID, "expected EIT event ID")
    expected = _expected_service(fleet, unit_id)

    root = _object(_decode(raw), "part metadata")
    _expect_int(root, "schemaVersion", 1, "part metadata")
    if root.get("state") != "complete":
        raise ValueError("part metadata.state: expected complete")
    for flag in ("partialStart", "partialEnd"):
        if root.get(flag) is not False:
            raise ValueError(f"part metadata.{flag}: expected false")
    _expect_int(root, "missingFragments", 0, "part metadata")

    sid, network_id = expected["sid"], expected["network_id"]
    service = _object(root.get("service"), "service")
    program = _object(root.get("program"), "program")
    for label, row in (("service", service), ("program", program)):
        _expect_int(row, "serviceId", sid, label)
        _expect_int(row, "networkId", network_id, label)

    # The recorder writes the configured channel token verbatim and hardcodes
    # channel.type to GR even for BS. Only compare the token, not the type.
    channel = _object(service.get("channel"), "service.channel").get("channel")
    if type(channel) is not str or channel != expected["channel"]:
        raise ValueError("service.channel.channel: expected fleet channel token")

    _expect_int(program, "eventId", event_id, "program")
    program_id = program.get("id")
    if type(program_id) is not int or program_id <= 0:
        raise ValueError("program.id: expected positive integer")

    return {
        "unit": unit_id,
        "sid": sid,
        "network_id": network_id,
        "event_id": event_id,
        "program_id": program_id,
        "scope": "offline metadata comparison only; not source, coverage, media linkage, A/V or CM proof",
    }

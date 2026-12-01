"""Verify pinned, offline spare-media registrations without opening a device."""
import hashlib

from x96_artifacts import SHA
from x96_fleet import fields, match, number, validate_fleet
from x96_stage_evidence import check_registered_spare


MAX_REGISTRATION = 32 * 1024
_UNITS = ("unit1", "unit2", "unit3")


def _check_medium(fleet, unit, media):
    try:
        check_registered_spare(fleet, unit, media)
        return
    except ValueError:
        pass
    raise ValueError(f"spare registration: invalid registered medium for {unit}")


def verify_spare_registration(fleet, release, raw: bytes, *, registration_sha256) -> dict:
    """Return the three registered media after checking the exact pinned bytes.

    Obtain the release name and SHA-256 independently of this registration.
    A match does not establish pin provenance, media presence, or permission
    to write or boot. The returned media identities are not redacted.
    """
    # x96_boot imports x96_release, which may itself use this verifier.
    from x96_boot import parse_object
    from x96_release import RELEASE

    match(release, RELEASE, "expected release")
    match(registration_sha256, SHA, "independent registration SHA-256")
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_REGISTRATION:
        raise ValueError("spare registration: expected bounded UTF-8 JSON bytes")
    if hashlib.sha256(raw).hexdigest() != registration_sha256:
        raise ValueError("spare registration: independent SHA-256 mismatch")

    try:
        record = parse_object(raw, "spare registration")
    except ValueError:
        record = None
    # Do not chain parser errors; the decoder may retain the raw registration.
    if record is None:
        raise ValueError("spare registration: expected a JSON object with no duplicate fields")
    fields(record, ("schema", "release", "units"), "spare registration")
    number(record["schema"], 1, 1, "spare registration schema")
    if record["release"] != release:
        raise ValueError("spare registration: release mismatch")
    media_by_unit = fields(record["units"], _UNITS, "spare registration units")

    try:
        fleet = validate_fleet(fleet)
    except ValueError:
        fleet = None
    if fleet is None:
        raise ValueError("spare registration: invalid fleet")
    fields(fleet["units"], _UNITS, "spare registration fleet units")

    identities, fat_ids = set(), set()
    for unit in _UNITS:
        media = media_by_unit[unit]
        _check_medium(fleet, unit, media)
        if media["partition"] != 1:
            raise ValueError("spare registration: only the first MBR partition is supported")
        kind = media["kind"]
        # USB VID/PID is not part of the unique physical identity.
        identity = kind, media["cid" if kind == "sd" else "serial"]
        if identity in identities:
            raise ValueError("spare registration: duplicate spare physical identity")
        if media["fat_id"] in fat_ids:
            raise ValueError("spare registration: duplicate spare FAT ID")
        identities.add(identity)
        fat_ids.add(media["fat_id"])
    return media_by_unit

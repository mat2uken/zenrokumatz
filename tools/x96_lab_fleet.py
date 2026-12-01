"""Recheck an entire independently pinned offline laboratory release."""
import hashlib
from pathlib import Path

from x96_artifacts import SHA, plain_file, regular
from x96_boot import parse_object
from x96_fleet import fields, match, number, validate_fleet
from x96_release import RELEASE, pin_common_sums, verify_inventory_lab, verify_spare_lab

MAX_LAB_RECORD = 64 * 1024


def _directory(path):
    if path.is_symlink() or not path.is_dir():
        raise ValueError("lab fleet: expected an ordinary release directory")
    return path


def _load_record(root, release, pin, uids, expected):
    match(pin, SHA, "independent lab release record SHA-256")
    raw = plain_file(root / "release-record.json", MAX_LAB_RECORD)
    if hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("lab fleet: independent release record SHA-256 mismatch")
    try:
        record = parse_object(raw, "lab fleet record")
    except ValueError:
        raise ValueError("lab fleet: invalid or duplicate release record fields") from None
    fields(record, ("schema", "release", "os_id", "deployable", "units", *expected), "lab fleet record")
    number(record["schema"], 1, 1, "lab record schema")
    if record["release"] != release or record["deployable"] is not False:
        raise ValueError("lab fleet: record must match the release and explicitly forbid deployment")
    match(record["os_id"], SHA, "lab record OS ID")
    if any(record[field] != value for field, value in expected.items()):
        raise ValueError("lab fleet: record differs from the independent registration or common export")
    rows = fields(record["units"], uids, "lab fleet units")
    for row in rows.values():
        fields(row, ("image_sha256", "manifest_sha256"), "lab fleet unit record")
        for key in row:
            match(row[key], SHA, f"lab fleet {key}")
    return record


def verify_lab_fleet(fleet, release, root: Path, *, record_sha256, common_sums: bytes, common_sums_sha256,
                     registration=None, registration_sha256=None):
    """Require one record and a verified matching image for every current unit.

    A registration plus a separate registration pin selects the spare lab
    profile. Neither is used for the legacy lab profile. The directory is
    caller-controlled: the directory and all ancestors must stay stable and
    trusted. Pinned per-unit copies prove bytes, not pathname confinement.
    Only ordinary image files are supported; no mount or network operations.
    Record/common/registration pins must be taken from independent evidence.
    A match never authorizes any real write, boot, or service start.
    """
    match(release, RELEASE, "expected lab release")
    fleet = validate_fleet(fleet)
    root = _directory(root)
    uids = tuple(sorted(fleet["units"]))
    if (registration is None) != (registration_sha256 is None):
        raise ValueError("lab fleet: registration bytes and independent pin are required together")
    options = dict(common_sums=common_sums, common_sums_sha256=common_sums_sha256)
    expected = {}
    if registration is not None:
        match(registration_sha256, SHA, "independent spare registration SHA-256")
        expected = {"spare_registration_sha256": registration_sha256, "common_sums_sha256": common_sums_sha256}
        options.update(registration=registration, registration_sha256=registration_sha256)
        check = verify_spare_lab
    else:
        check = verify_inventory_lab
    record = _load_record(root, release, record_sha256, uids, expected)
    sums = pin_common_sums(common_sums, common_sums_sha256)
    names = {uid: fleet["boards"][fleet["units"][uid]["board"]]["dtb"] for uid in uids}
    if not {"Image", "rootfs.cpio.uboot", *names.values()} <= sums.keys():
        raise ValueError("lab fleet: common export sums omit a boot member")
    if len({sums[name] for name in names.values()}) != len(uids):
        raise ValueError("lab fleet: each unit must have a distinct DTB SHA-256")
    images = {}
    for uid in uids:
        directory = _directory(root / uid)
        images[uid] = regular(directory / f"x96max-{uid}-{release}.img")
    results = {}
    for uid, image in images.items():
        row = record["units"][uid]
        proof = check(fleet, uid, release, image, row["image_sha256"], row["manifest_sha256"], **options)
        if (proof.get("unit") != uid or proof.get("release") != release or proof.get("os_id") != record["os_id"]
                or proof.get("deployable") is not False or proof.get("write_authorized") is not False):
            raise ValueError("lab fleet: unit evidence is not from this non-deployable release")
        expected_files = {"kernel": sums["Image"], "rootfs": sums["rootfs.cpio.uboot"], "dtb": sums[names[uid]]}
        if any(proof["files"][key]["sha256"] != pin for key, pin in expected_files.items()):
            raise ValueError("lab fleet: per-unit boot members differ from the common export")
        results[uid] = proof
    return {"release": release, "os_id": record["os_id"], "profile": "spare" if registration is not None else "inventory",
            "record_sha256": record_sha256, "common_sums_sha256": common_sums_sha256, **expected,
            "deployable": False, "write_authorized": False, "boot_authorized": False, "units": results}

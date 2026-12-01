"""Verify one completed offline MBR/FAT image against a separately pinned release."""
import hashlib
import os
import re
from pathlib import Path
import stat
import struct
import subprocess
import tempfile

from x96_artifacts import (MIB, SHA, check_dtb, check_kernel, check_lab_init, hash_file, initial_rootfs,
                           open_regular, parse_sums, plain_file, regular)
from x96_fleet import fields, get_unit, load_json, match, number, validate_media
from x96_media_geometry import FAT_BYTES, FAT_SECTORS, PARTITION_START, SECTOR_BYTES

RELEASE = r"[a-z0-9][a-z0-9.-]{0,63}"
MAX_IMAGE = 512 * MIB
MANIFEST = "manifest.json"


def boot_offset(image, fat_id=None):
    with regular(image).open("rb") as source:
        mbr = source.read(512)
    length = image.stat().st_size
    if not 512 <= length <= MAX_IMAGE or len(mbr) != 512 or mbr[510:] != b"\x55\xaa":
        raise ValueError("expected a bounded MBR image")
    start, sectors = struct.unpack_from("<II", mbr, 454)
    if (mbr[446] not in (0, 0x80) or mbr[450] != 0x0c or any(mbr[462:510])
            or (start, sectors) != (PARTITION_START, FAT_SECTORS) or (start + sectors) * SECTOR_BYTES != length):
        raise ValueError("expected exactly one FAT32 LBA partition of 128 MiB at 1 MiB")
    with image.open("rb") as source:
        source.seek(start * 512)
        bpb = source.read(SECTOR_BYTES)
    check_fat_boot_sector(bpb, sectors, fat_id)
    return start * SECTOR_BYTES


def check_fat_boot_sector(bpb, sectors, fat_id=None):
    """Check the captured BPB of a bounded FAT32 partition."""
    if len(bpb) != SECTOR_BYTES or bpb[510:] != b"\x55\xaa":
        raise ValueError("invalid FAT boot sector signature")
    bytes_per_sector = struct.unpack_from("<H", bpb, 11)[0]
    cluster = bpb[13]
    reserved, fats = struct.unpack_from("<HB", bpb, 14)
    total, fat32_size = struct.unpack_from("<II", bpb, 32)
    root_cluster = struct.unpack_from("<I", bpb, 44)[0]
    entries = (total - reserved - fats * fat32_size) // max(1, cluster)
    if (bytes_per_sector != SECTOR_BYTES
            or cluster not in (1, 2, 4, 8, 16, 32, 64, 128) or not reserved
            or fats not in (1, 2) or not fat32_size or total != sectors
            or struct.unpack_from("<H", bpb, 17)[0] != 0
            or struct.unpack_from("<H", bpb, 19)[0] != 0
            or struct.unpack_from("<H", bpb, 22)[0] != 0
            or entries < 65525 or not 2 <= root_cluster <= entries + 1
            or fat32_size * 512 < (entries + 2) * 4):
        raise ValueError("partition boot sector does not describe a contained FAT32 volume")
    if fat_id is not None:
        serial = f"{struct.unpack_from('<I', bpb, 67)[0]:08X}"
        if bpb[66] != 0x29 or serial != fat_id.replace("-", ""):
            raise ValueError("FAT volume ID differs from the inventory")


def expected_paths(unit_id, board):
    return {"kernel": f"{unit_id}-Image", "dtb": f"{unit_id}-{board['dtb']}",
            "rootfs": f"{unit_id}-rootfs.cpio.uboot", "config": f"{unit_id}-config.json"}


def offline_mtools(image, offset):
    # -i makes mtools open this already checked ordinary file, not an OS disk.
    image_arg = f"{image.resolve()}@@{offset}"
    def run(command, *args):
        result = subprocess.run([command, "-i", image_arg, *args], check=False,
                                capture_output=True, text=True, timeout=90)
        if result.returncode:
            raise ValueError(f"{command}: could not read the offline FAT")
        return result.stdout.splitlines()
    return run


def public_lab_config(unit_id, unit, release, os_id):
    return {"schema": 1, "unit": unit_id, "release": release, "os_id": os_id,
            "hostname": unit["hostname"], "ipv4": unit["ipv4"], "service": unit["service"],
            "purpose": "lab-only; no private identity"}


def check_release_metadata(data, fleet, unit_id, release):
    unit = get_unit(fleet, unit_id)
    return _check_release_metadata(data, fleet, unit, unit_id, release, unit["media"])


def _check_release_metadata(data, fleet, unit, unit_id, release, expected_media, lab_pins=None):
    required = ("schema", "unit", "release", "os_id", "board", "media", "aml_dt",
                "mac", "host_key", "tuner", "files")
    fields(data, required + tuple(lab_pins or ()), "manifest")
    if lab_pins is not None and any(data[key] != expected for key, expected in lab_pins.items()):
        raise ValueError("spare lab manifest differs from its independent registration or common export")
    number(data["schema"], 1, 1, "manifest.schema")
    match(data["os_id"], SHA, "manifest.os_id")
    if data["unit"] != unit_id or data["release"] != release:
        raise ValueError("manifest has a different machine or release")
    validate_media(data["media"], "manifest.media")
    if data["media"] != expected_media:
        raise ValueError("manifest.media does not match the expected medium")
    for key in ("board", "aml_dt", "mac", "host_key", "tuner"):
        if data[key] != unit[key]:
            raise ValueError(f"manifest.{key} does not match the inventory")
    board = fleet["boards"][unit["board"]]
    names = expected_paths(unit_id, board)
    files = fields(data["files"], names, "manifest.files")
    for role, name in names.items():
        row = fields(files[role], ("name", "bytes", "sha256"), f"manifest.files.{role}")
        if row["name"] != name:
            raise ValueError(f"wrong FAT filename for {role}")
        number(row["bytes"], 1, MAX_IMAGE, f"manifest.files.{role}.bytes")
        match(row["sha256"], SHA, f"manifest.files.{role}.sha256")
    return board, names


def verify_release(fleet, unit_id, release, image, image_sha, manifest_sha):
    """Return evidence for the image file only; no media/boot authorization."""
    medium = get_unit(fleet, unit_id)["media"]
    return _verify_image(fleet, unit_id, release, image, image_sha, manifest_sha, medium)


def pin_common_sums(raw, sha256):
    match(sha256, SHA, "independent common export sums SHA-256")
    if type(raw) is not bytes or not 1 <= len(raw) <= 64 * 1024 or hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError("common export sums differ from the independent SHA-256")
    return parse_sums(raw)


def _lab_common_pins(fleet, unit, raw, pin):
    sums = pin_common_sums(raw, pin)
    dtb = fleet["boards"][unit["board"]]["dtb"]
    if not {"Image", dtb, "rootfs.cpio.uboot"} <= sums.keys():
        raise ValueError("independent common export sums omit a boot member")
    return {"kernel": sums["Image"], "dtb": sums[dtb], "rootfs": sums["rootfs.cpio.uboot"]}


def verify_inventory_lab(fleet, unit_id, release, image, image_sha, manifest_sha, *, common_sums, common_sums_sha256):
    """Verify a stop-only lab image using active inventory IDs, never as a spare."""
    unit = get_unit(fleet, unit_id)
    common = _lab_common_pins(fleet, unit, common_sums, common_sums_sha256)
    outcome = _verify_image(fleet, unit_id, release, image, image_sha, manifest_sha, unit["media"],
                            lab_pins={}, common=common)
    return {**outcome, "common_sums_sha256": common_sums_sha256, "deployable": False,
            "scope": "offline inventory-ID lab image; not for physical media or deployment"}


def verify_spare_lab(fleet, unit_id, release, image, image_sha, manifest_sha, *, registration, registration_sha256,
                     common_sums, common_sums_sha256):
    """Check a lab-only image bound to a separately pinned spare registration."""
    from x96_spare_registration import verify_spare_registration

    unit = get_unit(fleet, unit_id)
    spares = verify_spare_registration(fleet, release, registration, registration_sha256=registration_sha256)
    common = _lab_common_pins(fleet, unit, common_sums, common_sums_sha256)
    pins = {"spare_registration_sha256": registration_sha256, "common_sums_sha256": common_sums_sha256}
    outcome = _verify_image(fleet, unit_id, release, image, image_sha, manifest_sha, spares[unit_id],
                            lab_pins=pins, common=common)
    return {**outcome, **pins, "deployable": False,
            "scope": "offline spare-bound lab image; no medium observation, write, boot, or deployment"}


def _verify_image(fleet, unit_id, release, image, image_sha, manifest_sha, medium, *, lab_pins=None, common=None):
    match(release, RELEASE, "release")
    match(image_sha, SHA, "pinned image SHA-256")
    match(manifest_sha, SHA, "pinned manifest SHA-256")
    if image.name != f"x96max-{unit_id}-{release}.img" or "@@" in str(image.resolve()):
        raise ValueError("image filename does not match the selected unit and release")
    with tempfile.TemporaryDirectory(prefix="x96-release-") as work:
        directory = Path(work)
        # All later parses use the same pinned, private bytes, never the original pathname.
        private = directory / "candidate.img"
        copy_image(image, private, image_sha)
        return _verify_snapshot(fleet, unit_id, release, private, directory, image_sha, manifest_sha, medium, lab_pins, common)


def copy_image(image, private, expected_sha):
    digest = hashlib.sha256()
    with open_regular(regular(image)) as source, private.open("xb") as destination:
        remaining = os.fstat(source.fileno()).st_size
        if not 512 <= remaining <= MAX_IMAGE:
            raise ValueError("expected a bounded offline image file")
        while remaining:
            block = source.read(min(MIB, remaining))
            if not block:
                raise ValueError("image shrank during inspection")
            remaining -= len(block)
            digest.update(block)
            destination.write(block)
        if source.read(1) or digest.hexdigest() != expected_sha:
            raise ValueError("image SHA-256 differs from the independent release record")


def partition_evidence(image, offset):
    """Digest exactly the FAT from the already validated, private image snapshot."""
    with open_regular(regular(image)) as source:
        length = os.fstat(source.fileno()).st_size - offset
        if length != FAT_BYTES:
            raise ValueError("invalid FAT partition byte length")
        source.seek(offset)
        return {"offset": offset, "bytes": length,
                "sha256": hashlib.file_digest(source, "sha256").hexdigest()}


def _verify_snapshot(fleet, unit_id, release, image, directory, image_sha, manifest_sha, medium, lab_pins, common):
    lab = lab_pins is not None
    unit = get_unit(fleet, unit_id)
    offset = boot_offset(image, medium["fat_id"])
    run = offline_mtools(image, offset)
    listing = run("mdir", "-a", "-b", "::/")
    if any(not re.fullmatch(r"::/[A-Za-z0-9][A-Za-z0-9_.-]*", name) for name in listing):
        raise ValueError("FAT contains unexpected path or directory")
    listed = [name[3:] for name in listing]
    if len({name.lower() for name in listed}) != len(listed) or MANIFEST not in listed:
        raise ValueError("FAT has ambiguous filenames or no manifest")
    manifest_path = directory / MANIFEST
    run("mcopy", f"::/{MANIFEST}", str(manifest_path))
    raw_manifest = plain_file(manifest_path, 64 * 1024)
    if hashlib.sha256(raw_manifest).hexdigest() != manifest_sha:
        raise ValueError("FAT manifest differs from the independent release record")
    if lab:
        # Local import because x96_boot also owns boot checks using this module.
        from x96_boot import parse_object
        manifest = parse_object(raw_manifest, "lab manifest")
    else:
        manifest = load_json(manifest_path)
    board, names = _check_release_metadata(manifest, fleet, unit, unit_id, release, medium, lab_pins)
    if common is not None and any(manifest["files"][role]["sha256"] != pin for role, pin in common.items()):
        raise ValueError("spare lab boot members differ from the independently pinned common export")
    if set(listed) != {MANIFEST, *names.values()}:
        raise ValueError("FAT file set differs from manifest")
    for role, name in names.items():
        member = directory / name
        run("mcopy", f"::/{name}", str(member))
        data = manifest["files"][role]
        if regular(member).stat().st_size != data["bytes"] or hash_file(member) != data["sha256"]:
            raise ValueError(f"FAT file length or SHA-256 mismatch: {name}")
    check_kernel(directory / names["kernel"])
    check_dtb(directory / names["dtb"], board)
    _, entries = initial_rootfs(directory / names["rootfs"])
    init_mode, init_data = entries.get("init", (0, b""))
    if not stat.S_ISREG(init_mode) or not init_mode & 0o111 or not init_data:
        raise ValueError("common rootfs has no executable early init")
    id_mode, id_data = entries.get("etc/x96/os-id", (0, b""))
    if (not stat.S_ISREG(id_mode) or bytes(id_data) != (manifest["os_id"] + "\n").encode()
            or any(name in entries for name in ("root/.ssh/authorized_keys", "etc/bcas/tokens",
                                                 "etc/bcas/cardrelay.conf", "etc/default/bcas-linux"))
            or any(name.startswith("etc/dropbear/dropbear_") for name in entries)):
        raise ValueError("common rootfs has the wrong OS ID or contains machine credentials")
    bundle_path = directory / names["config"]
    raw_bundle = plain_file(bundle_path, 4 * MIB)
    bundle = parse_object(raw_bundle, "lab public config") if lab else load_json(bundle_path)
    if (not isinstance(bundle, dict) or bundle.get("unit") != unit_id
            or bundle.get("os_id") != manifest["os_id"] or bundle.get("release") != release):
        raise ValueError("individual config does not match machine and release")
    if lab:
        public = public_lab_config(unit_id, unit, release, manifest["os_id"])
        number(bundle.get("schema"), 1, 1, "lab public schema")
        if bundle != public:
            raise ValueError("lab image requires the exact public lab config")
    if lab or bundle.get("purpose") == "lab-only; no private identity":
        check_lab_init(entries)
    return {"unit": unit_id, "release": release, **({"os_id": manifest["os_id"]} if lab else {}),
            "image_sha256": image_sha, "manifest_sha256": manifest_sha, "files": manifest["files"],
            "fat_partition": partition_evidence(image, offset),
            "scope": "offline FAT structure and member identity; no boot, config-schema or fleet equality verdict",
            "write_authorized": False}

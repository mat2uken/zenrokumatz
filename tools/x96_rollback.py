"""Verify an external recovery backup against a separately pinned manifest."""
import os
import re
import stat
import struct

from x96_artifacts import MIB, SHA, digest_member
from x96_boot import parse_object
from x96_boot_keys import verify_dropbear_host_key
from x96_fleet import fields, get_unit, match, number, validate_media
from x96_media_geometry import FAT_BYTES, FAT_OFFSET, FAT_SECTORS, SECTOR_BYTES
from x96_release import RELEASE, check_fat_boot_sector

MANIFEST = "rollback.json"
BASE_FILES = {"boot": "old-boot-fat.img", "env": "old-uboot-env.txt",
              "host_key": "old-host-key", "identity": "old-identity.bundle"}
EXT4 = "old-root-ext4.img"


def _check_env(raw, unit):
    values = {}
    try:
        for line in raw.decode("ascii").removesuffix("\n").split("\n"):
            key, sep, value = line.partition("=")
            if (not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,95}", key)
                    or key in values or not re.fullmatch(r"[ -~]*", value)):
                raise ValueError("rollback env has malformed or duplicate variables")
            values[key] = value
    except UnicodeError:
        raise ValueError("rollback env is not ASCII") from None
    if (not values.get("bootcmd") or values.get("aml_dt") != unit["aml_dt"]
            or values.get("ethaddr", "").lower() != unit["mac"]):
        raise ValueError("rollback env lacks matching boot command, aml_dt, or chassis MAC")


def _check_ext4(raw, length):
    if len(raw) < 2048 or length % SECTOR_BYTES or raw[1080:1082] != b"\x53\xef":
        raise ValueError("rollback ext4 partition has an invalid superblock")
    low = struct.unpack_from("<I", raw, 1028)[0]
    log = struct.unpack_from("<I", raw, 1048)[0]
    incompat = struct.unpack_from("<I", raw, 1120)[0]
    high = struct.unpack_from("<I", raw, 1360)[0] if incompat & 0x80 else 0
    blocks = (high << 32) | low
    if log > 6 or not blocks or blocks * (1024 << log) > length:
        raise ValueError("rollback ext4 partition is shorter than the filesystem")


def _root_geometry(kind, geometry, media):
    if kind == "ram":
        if geometry is not None:
            raise ValueError("rollback RAM boot does not have an ext4 root partition")
        return None
    row = fields(geometry, ("start_sectors", "sectors"), "independent rollback ext4 geometry")
    first = (FAT_OFFSET + FAT_BYTES) // SECTOR_BYTES
    start = number(row["start_sectors"], first, media["sectors"] - 4, "rollback ext4 start sector")
    sectors = number(row["sectors"], 4, media["sectors"] - start, "rollback ext4 sectors")
    return {"start_sectors": start, "sectors": sectors}


def verify_rollback_backup(fleet, unit_id, old_release, manifest_pin, directory, *, openssl_path, root_geometry=None):
    """Compare ordinary private backup files. Never open their embedded payloads or restore them."""
    unit = get_unit(fleet, unit_id)
    match(old_release, RELEASE, "old release")
    match(manifest_pin, SHA, "independent rollback manifest SHA-256")
    kind = unit["legacy_root"]
    geometry = _root_geometry(kind, root_geometry, unit["media"])
    names = dict(BASE_FILES)
    caps = {"boot": FAT_BYTES, "env": 64 * 1024, "host_key": 4096, "identity": 16 * MIB}
    if kind == "ext4":
        names["root"] = EXT4
        caps["root"] = geometry["sectors"] * SECTOR_BYTES
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
            raise ValueError("rollback directory permissions are not owner-only")
        digest, raw = digest_member(fd, MANIFEST, 64 * 1024, capture=True, private=True)
        if digest != manifest_pin:
            raise ValueError("rollback manifest differs from the independent SHA-256")
        manifest = fields(parse_object(raw, "rollback manifest"),
                          ("schema", "unit", "old_release", "legacy_root", "media", "root_geometry", "files"),
                          "rollback manifest")
        number(manifest["schema"], 1, 1, "rollback schema")
        validate_media(manifest["media"], "rollback media")
        if (manifest["unit"], manifest["old_release"], manifest["legacy_root"], manifest["media"]) != (
                unit_id, old_release, kind, unit["media"]):
            raise ValueError("rollback manifest differs from registered machine, old release, or old media")
        if _root_geometry(kind, manifest["root_geometry"], unit["media"]) != geometry:
            raise ValueError("rollback ext4 geometry differs from the independent record")
        file_rows = fields(manifest["files"], names, "rollback files")
        expected = {MANIFEST, *names.values()}
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.name not in expected:
                    raise ValueError("rollback directory has an unexpected member")
                expected.remove(entry.name)
        if expected:
            raise ValueError("rollback directory is missing a required member")
        for role, name in names.items():
            item = fields(file_rows[role], ("bytes", "sha256"), "rollback member")
            minimum = caps[role] if role in ("boot", "root") else 1
            size = number(item["bytes"], minimum, caps[role], "rollback member length")
            sha = match(item["sha256"], SHA, "rollback member SHA-256")
            actual, raw = digest_member(fd, name, caps[role], size=size, private=True,
                                        capture=role in ("env", "host_key"),
                                        prefix={"boot": SECTOR_BYTES, "root": 2048}.get(role, 0))
            if actual != sha:
                raise ValueError(f"rollback member SHA-256 mismatch: {role}")
            if role == "boot":
                check_fat_boot_sector(raw, FAT_SECTORS, unit["media"]["fat_id"])
            elif role == "env":
                _check_env(raw, unit)
            elif role == "host_key" and not verify_dropbear_host_key(raw, unit["host_key"], openssl_path=openssl_path):
                raise ValueError("rollback host key differs from the inventory")
            elif role == "root":
                _check_ext4(raw, size)
    finally:
        os.close(fd)
    # Only the independently authenticated manifest pin and role names are
    # public here. In particular, never print hashes of standalone credentials.
    return {"unit": unit_id, "old_release": old_release, "legacy_root": kind,
            "manifest_sha256": manifest_pin, "verified_roles": list(names),
            "scope": "offline backup files only; restoration and original medium not proven",
            "restore_authorized": False, "write_authorized": False}

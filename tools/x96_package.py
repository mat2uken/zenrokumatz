"""Package a lab-only common rootfs into separately labelled FAT image files."""
import json
from pathlib import Path
import secrets
import shutil
import struct
import subprocess
import tempfile

from x96_artifacts import (MIB, archive_text, check_lab_init, hash_file, initial_rootfs,
                           legacy_sums, open_regular, plain_file, regular)
from x96_fleet import match
from x96_media_geometry import FAT_BYTES, FAT_OFFSET, FAT_SECTORS, PARTITION_START
from x96_release import (MANIFEST, RELEASE, expected_paths, pin_common_sums, public_lab_config,
                         verify_release, verify_spare_lab)


def save_json(path, data):
    with path.open("x", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, indent=2, sort_keys=True)
        out.write("\n")


def pack_fat(directory, names, image, fat_id):
    part = directory / ".work.fat"
    with part.open("xb") as handle:
        handle.truncate(FAT_BYTES)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "X96RAMBOOT",
                    "-i", fat_id.replace("-", ""), str(part)],
                   check=True, capture_output=True, timeout=60)
    for name in (*names.values(), MANIFEST):
        subprocess.run(["mcopy", "-i", str(part), str(directory / name), f"::/{name}"],
                       check=True, capture_output=True, timeout=90)
    mbr = bytearray(FAT_OFFSET)
    mbr[440:444] = secrets.token_bytes(4)
    mbr[450] = 0x0c
    struct.pack_into("<II", mbr, 454, PARTITION_START, FAT_SECTORS)
    mbr[510:512] = bytes((0x55, 0xaa))
    with image.open("xb") as target, part.open("rb") as source:
        target.write(mbr)
        shutil.copyfileobj(source, target, MIB)
    part.unlink()


def package(fleet, release, common, dest):
    """Create an all-unit stop-only lab candidate; never open a real disk."""
    return _package(fleet, release, common, dest)


def package_spare_lab(fleet, release, common, dest, *, registration, registration_sha256, common_sums_sha256):
    """Use independent spare IDs only in regular, non-deployable image files."""
    from x96_spare_registration import verify_spare_registration

    spares = verify_spare_registration(fleet, release, registration, registration_sha256=registration_sha256)
    common_sums = plain_file(common / "SHA256SUMS", 64 * 1024)
    sums = pin_common_sums(common_sums, common_sums_sha256)
    verification = dict(registration=registration, registration_sha256=registration_sha256,
                        common_sums=common_sums, common_sums_sha256=common_sums_sha256)
    pins = {"spare_registration_sha256": registration_sha256, "common_sums_sha256": common_sums_sha256}
    return _package(fleet, release, common, dest, spares=spares, verification=verification, pins=pins, sums=sums)


def _package(fleet, release, common, dest, *, spares=None, verification=None, pins=None, sums=None):
    match(release, RELEASE, "release")
    if not dest.is_dir() or dest.is_symlink():
        raise ValueError("an existing ordinary release output directory is required")
    dest = dest.resolve()
    final = dest / release
    if final.exists() or final.is_symlink():
        raise ValueError("release output already exists; choose a new release")
    if sums is None:
        sums = legacy_sums(common / "SHA256SUMS")
    dtbs = {fleet["boards"][unit["board"]]["dtb"] for unit in fleet["units"].values()}
    required = {"Image", "rootfs.cpio.uboot", "rootfs.cpio.gz", *dtbs}
    if not required <= sums.keys():
        raise ValueError("common export is missing required artifact hashes")
    for name in required:
        if hash_file(common / name) != sums[name]:
            raise ValueError(f"common export SHA-256 mismatch: {name}")
    payload, entries = initial_rootfs(common / "rootfs.cpio.uboot")
    if payload != plain_file(common / "rootfs.cpio.gz", 96 * MIB):
        raise ValueError("common gzip differs from wrapped payload")
    os_id = match(archive_text(entries, "etc/x96/os-id").strip(), r"[0-9a-f]{64}", "common OS ID")
    # Until a real early validator exists, do not package an archive whose /init could reach services.
    check_lab_init(entries)
    record = {"schema": 1, "release": release, "os_id": os_id, "deployable": False, "units": {}}
    record.update(pins or {})
    with tempfile.TemporaryDirectory(prefix=".x96-stage-", dir=dest) as temp:
        stage = Path(temp) / release
        stage.mkdir(mode=0o700)
        for unit_id, unit in fleet["units"].items():
            board = fleet["boards"][unit["board"]]
            directory = stage / unit_id
            directory.mkdir(mode=0o700)
            names = expected_paths(unit_id, board)
            for role, source in {"kernel": "Image", "dtb": board["dtb"], "rootfs": "rootfs.cpio.uboot"}.items():
                target = directory / names[role]
                # Copy only the named common members, then independently compare the copied bytes.
                with open_regular(regular(common / source)) as reader, target.open("xb") as writer:
                    shutil.copyfileobj(reader, writer, MIB)
                if hash_file(target) != sums[source]:
                    raise ValueError(f"common artifact changed during packaging: {source}")
            save_json(directory / names["config"], public_lab_config(unit_id, unit, release, os_id))
            medium = unit["media"] if spares is None else spares[unit_id]
            manifest = {key: unit[key] for key in ("board", "aml_dt", "mac", "host_key", "tuner")}
            manifest["media"] = medium
            manifest.update(schema=1, unit=unit_id, release=release, os_id=os_id)
            manifest.update(pins or {})
            manifest["files"] = {role: {"name": name, "bytes": (directory / name).stat().st_size,
                                        "sha256": hash_file(directory / name)} for role, name in names.items()}
            manifest_path = directory / MANIFEST
            save_json(manifest_path, manifest)
            image = directory / f"x96max-{unit_id}-{release}.img"
            pack_fat(directory, names, image, medium["fat_id"])
            args = (fleet, unit_id, release, image, hash_file(image), hash_file(manifest_path))
            if spares is None:
                evidence = verify_release(*args)
            else:
                evidence = verify_spare_lab(*args, **verification)
            record["units"][unit_id] = {key: evidence[key] for key in ("image_sha256", "manifest_sha256")}
            for name in names.values():
                (directory / name).unlink()
        save_json(stage / "release-record.json", record)
        if final.exists() or final.is_symlink():
            raise ValueError("release output appeared while packaging")
        stage.rename(final)
    return {"path": str(final), **record}

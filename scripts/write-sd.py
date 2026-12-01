#!/usr/bin/env python3
"""Inspect or read back an explicitly selected external macOS disk (no image writes)."""
import argparse
import hashlib
import plistlib
import re
import subprocess
import sys
from pathlib import Path


def check_disk(info, device, image_size):
    if not re.fullmatch(r"/dev/disk[0-9]+", device):
        raise ValueError("Specify a whole disk, for example /dev/disk4.")
    if info.get("DeviceNode") != device or info.get("WholeDisk") is not True:
        raise ValueError("The selected device is not a whole disk.")
    if info.get("Internal") is not False:
        raise ValueError("Internal disks are not accepted.")
    if info.get("VirtualOrPhysical") != "Physical":
        raise ValueError("Select a physical SD card or USB card reader.")
    if info.get("Writable") is not True:
        raise ValueError("The selected disk is not writable.")
    if info.get("TotalSize", 0) < image_size:
        raise ValueError("The image is larger than the selected disk.")


def hash_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", type=Path, required=True)
    parser.add_argument("--device", required=True, help="External whole disk from diskutil list external physical")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--erase", action="store_true", help=argparse.SUPPRESS)
    action.add_argument("--verify-only", action="store_true", help="Verify an already written disk without rewriting it")
    parser.add_argument("--only", action="append", help=argparse.SUPPRESS)
    action.add_argument("--update-boot", action="store_true",
                        help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.erase or args.update_boot or args.only:
        parser.error("legacy write disabled: the target medium is not independently verified")
    if sys.platform != "darwin":
        parser.error("Run this command on macOS.")
    if not re.fullmatch(r"/dev/disk[0-9]+", args.device):
        parser.error("Use /dev/diskN, not a partition or /dev/rdiskN.")
    image = args.image.resolve(strict=True)
    if not image.is_file():
        parser.error("The reference must be a regular offline image file.")
    size = image.stat().st_size
    if size == 0:
        parser.error("The image is empty.")
    info = plistlib.loads(subprocess.check_output(["diskutil", "info", "-plist", args.device]))
    check_disk(info, args.device, size)
    expected = hash_file(image)
    manifest = {name: digest for digest, name in
                (line.split() for line in image.with_name("SHA256SUMS").read_text().splitlines())}
    if manifest.get(image.name) != expected:
        raise ValueError("Image SHA-256 does not match SHA256SUMS.")
    print(f"Image: {image} ({size} bytes)")
    print(f"Target: {args.device}, {info.get('MediaName')}, {info['TotalSize']} bytes", flush=True)
    if not args.verify_only:
        print("Inspection only. Verification is available for an offline external disk.")
        return
    raw = args.device.replace("/dev/disk", "/dev/rdisk", 1)
    # Compare exact bytes without mounting, unmounting, ejecting or changing a disk.
    count = (size + 4 * 1024 * 1024 - 1) // (4 * 1024 * 1024)
    reader = subprocess.Popen(["sudo", "/bin/dd", f"if={raw}", "bs=4m", f"count={count}"],
                              stdout=subprocess.PIPE)
    digest = hashlib.sha256()
    remaining = size
    with reader.stdout:
        while remaining:
            chunk = reader.stdout.read(min(4 * 1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
        while reader.stdout.read(4 * 1024 * 1024):
            pass
    if reader.wait() or remaining or digest.hexdigest() != expected:
        raise RuntimeError("SD read-back verification failed: bytes do not match the reference image.")
    print(f"Read-back SHA-256: {expected} (legacy byte comparison, not deployment approval)")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))

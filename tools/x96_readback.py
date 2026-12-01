"""Compare a held FAT partition FD to trusted offline image evidence. Never write."""
import hashlib
import os

from x96_artifacts import MIB, SHA
from x96_block_fd import validate_block_fd
from x96_fleet import fields, match, number
from x96_media_geometry import FAT_BYTES, FAT_OFFSET


def verify_partition_readback(selection, fd, expected):
    """Return a readback comparison, not permission to write, mount or reboot.

    ``expected`` is the fat_partition evidence from successful independent
    image/manifest pin verification. It never comes from the medium read here.
    The caller preserves and owns the selected block FD. This function takes
    its own reference and uses positional reads of the partition, not its
    pathname or the whole-disk offset.
    """
    fields(expected, ("offset", "bytes", "sha256"), "FAT partition evidence")
    number(expected["offset"], FAT_OFFSET, FAT_OFFSET, "FAT image offset")
    length = number(expected["bytes"], FAT_BYTES, FAT_BYTES, "FAT partition length")
    pin = match(expected["sha256"], SHA, "FAT partition SHA-256")
    if type(fd) is not int or fd < 0:
        raise ValueError("read-back requires an already-open block FD")
    held = os.dup(fd)
    try:
        before = validate_block_fd(selection, held)
        if before.size_bytes != length:
            raise ValueError("partition byte length differs from the pinned image")
        digest = hashlib.sha256()
        pos = 0
        while pos < length:
            block = os.pread(held, min(4 * MIB, length - pos), pos)
            if not block:
                raise ValueError("short partition read-back")
            digest.update(block)
            pos += len(block)
        after = validate_block_fd(selection, held)
        if after != before:
            raise ValueError("partition changed during read-back")
        if digest.hexdigest() != pin:
            raise ValueError("partition read-back SHA-256 differs from the pinned image")
    finally:
        os.close(held)
    return {"device": before.device, "devnum": before.devnum, "disk_sequence": before.disk_sequence,
            "bytes": length, "sha256": pin, "write_authorized": False, "boot_authorized": False}

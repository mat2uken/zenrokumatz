"""Check Linux mount evidence without mounting, unmounting or opening a block device."""
from contextlib import contextmanager
from dataclasses import dataclass
import os
import re

_DEVNUM = r"(?:0|[1-9][0-9]{0,3}):(?:0|[1-9][0-9]{0,6})"
_MOUNT_ID = r"[1-9][0-9]{0,9}"
_ESCAPES = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}
_MOUNT_FLAGS = frozenset({"ro", "nodev", "nosuid", "noexec"})
_BOOT_DEVICE = r"/dev/(?:mmcblk(?:0|[1-9][0-9]*)p|sd[a-z]+)[1-9][0-9]*"
_BOOT_PATH = r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+"
MAX_MOUNTINFO = 1024 * 1024
MAX_FDINFO = 16 * 1024


@dataclass(frozen=True)
class MountRow:
    mount_id: int
    parent_id: int
    devnum: str
    root: str
    target: str
    mount_flags: frozenset
    optional: tuple
    fstype: str
    source: str
    super_flags: frozenset


def _unescape(token):
    def found(match):
        try:
            return _ESCAPES[match[1]]
        except KeyError:
            raise ValueError("mountinfo: unsupported path escape") from None
    return re.sub(r"\\([0-7]{3}|.|$)", found, token)


def _absolute_path(token):
    result = _unescape(token)
    if not result.startswith("/") or (result != "/" and any(
            piece in ("", ".", "..") for piece in result[1:].split("/"))):
        raise ValueError("mountinfo: noncanonical mount path")
    return result


def _flags(token):
    bits = token.split(",")
    if "" in bits or len(set(bits)) != len(bits) or len({"ro", "rw"} & set(bits)) != 1:
        raise ValueError("mountinfo: invalid flags")
    return frozenset(bits)


def parse_mountinfo(text):
    """Parse bounded saved /proc/self/mountinfo, preserving Linux mount IDs."""
    if not isinstance(text, str) or not 0 < len(text) <= MAX_MOUNTINFO:
        raise ValueError("mountinfo: missing or oversized report")
    if any(ord(ch) < 32 and ch != "\n" for ch in text) or "\x7f" in text:
        raise ValueError("mountinfo: raw control in report")
    rows = []
    ids = set()
    for line in text.removesuffix("\n").split("\n"):
        cols = line.split(" ")
        if len(cols) < 10 or "" in cols or cols[-4] != "-" or "-" in cols[:6]:
            raise ValueError("mountinfo: malformed fields")
        number, parent, devnum, root, target, opts, *optional = cols[:-4]
        fs, source, super_opts = cols[-3:]
        if (not re.fullmatch(_MOUNT_ID, number) or not re.fullmatch(_MOUNT_ID, parent)
                or not re.fullmatch(_DEVNUM, devnum) or int(number) in ids
                or not re.fullmatch(r"[a-zA-Z0-9_.+-]+", fs)
                or any(flag == "-" for flag in optional)):
            raise ValueError("mountinfo: invalid or duplicate mount identity")
        ids.add(int(number))
        rows.append(MountRow(int(number), int(parent), devnum, _absolute_path(root),
                             _absolute_path(target), _flags(opts), tuple(optional),
                             fs, _unescape(source), _flags(super_opts)))
    return tuple(rows)


def parse_fd_mount_id(text):
    """Extract exactly one mnt_id from saved /proc/self/fdinfo/<open-fd>."""
    if not isinstance(text, str) or not 0 < len(text) <= MAX_FDINFO:
        raise ValueError("fdinfo: missing or oversized report")
    values = []
    for line in text.removesuffix("\n").split("\n"):
        key, sep, value = line.partition(":")
        if not sep or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise ValueError("fdinfo: malformed report")
        if key == "mnt_id":
            val = value.strip(" \t")
            if not re.fullmatch(_MOUNT_ID, val):
                raise ValueError("fdinfo: invalid mount ID")
            values.append(int(val))
    if len(values) != 1:
        raise ValueError("fdinfo: expected exactly one mount ID")
    return values[0]


@dataclass(frozen=True)
class MountEvidence:
    """Identity for one snapshot, not a permission or a proof of the report origin."""
    row: MountRow
    disk_sequence: int


def check_mount_target(target):
    if not isinstance(target, str) or not re.fullmatch(_BOOT_PATH, target):
        raise ValueError("mount evidence: invalid expected target")
    return target


@contextmanager
def open_mount_target(target):
    """Open an owned, stable non-autofs path without following path symlinks.

    No explicit mount is performed, but a Linux lookup can trigger autofs.
    The caller must control the path and keep the mount topology stable.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for name in check_mount_target(target).split("/")[1:]:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def check_mount_evidence(mountinfo, fdinfo, *, target, device, devnum, fd_devnum, disk_sequence):
    """Bind a read-only FAT mount record and directory FD report to a selected partition."""
    check_mount_target(target)
    if (not isinstance(device, str) or not re.fullmatch(_BOOT_DEVICE, device)
            or not isinstance(devnum, str) or not re.fullmatch(_DEVNUM, devnum)
            or devnum.startswith("0:")):
        raise ValueError("mount evidence: invalid expected target or device")
    if type(disk_sequence) is not int or not 1 <= disk_sequence <= (1 << 64) - 1:
        raise ValueError("mount evidence: invalid disk sequence")
    return _check_vfat_mount(parse_mountinfo(mountinfo), fdinfo, target=target, source=device,
                             devnum=devnum, fd_devnum=fd_devnum, disk_sequence=disk_sequence)


def _check_vfat_mount(rows, fdinfo, *, target, source, devnum, fd_devnum, disk_sequence):
    """Shared comparison; the caller establishes the expected source independently."""
    at_target = [row for row in rows if row.target == target]
    if len(at_target) != 1:
        raise ValueError("mount evidence: missing or stacked target")
    row = at_target[0]
    if (row.devnum != devnum or fd_devnum != devnum or row.mount_id != parse_fd_mount_id(fdinfo)
            or row.root != "/" or row.source != source or row.fstype != "vfat"):
        raise ValueError("mount evidence: wrong device, filesystem, root, or open directory")
    if (not _MOUNT_FLAGS <= row.mount_flags or "ro" not in row.super_flags or row.optional):
        raise ValueError("mount evidence: expected private read-only FAT with nodev,nosuid,noexec")
    if any(other is not row and (other.target.startswith(target + "/") or other.devnum == devnum)
           for other in rows):
        raise ValueError("mount evidence: target has a submount or aliased device")
    return MountEvidence(row, disk_sequence)


def check_mount_unchanged(before, after):
    if not isinstance(before, MountEvidence) or not isinstance(after, MountEvidence) or before != after:
        raise ValueError("mount evidence: media or mount changed while reading")

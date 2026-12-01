"""Prove an already-open private ram staging root without mounting anything."""
from dataclasses import dataclass
import fcntl
import os
import stat

from x96_linux_mount_sample import linux_fs_magic, sample_linux_mounts
from x96_mount_evidence import (MountRow, check_mount_target, open_mount_target,
                                parse_fd_mount_id, parse_mountinfo)

TMPFS_MAGIC = 0x01021994
RAM_FLAGS = frozenset({"rw", "nodev", "nosuid", "noexec"})
RAM_SUPER_FLAGS = frozenset({"rw", "noswap"})


@dataclass(frozen=True)
class RamStageEvidence:
    """A point-in-time witness, not authorization or a lifetime guarantee."""

    mount: MountRow
    namespace: tuple[int, int]
    directory: tuple[int, int]


def check_ram_mount(mountinfo, fdinfo, target_fdinfo, *, target, devnum):
    """Bind two reported directory FDs to one entire private noswap tmpfs."""
    check_mount_target(target)
    rows = parse_mountinfo(mountinfo)
    if any(row.fstype == "autofs" and (row.target in ("/", target) or target.startswith(row.target + "/"))
           for row in rows):
        raise ValueError("RAM stage: autofs is not allowed on the target path")
    matches = [row for row in rows if row.target == target]
    if len(matches) != 1:
        raise ValueError("RAM stage: missing or stacked mount target")
    row = matches[0]
    if (row.root != "/" or row.fstype != "tmpfs" or row.devnum != devnum
            or row.mount_id != parse_fd_mount_id(fdinfo) or row.mount_id != parse_fd_mount_id(target_fdinfo)):
        raise ValueError("RAM stage: expected the opened tmpfs mount root")
    if not RAM_FLAGS <= row.mount_flags or not RAM_SUPER_FLAGS <= row.super_flags or row.optional:
        raise ValueError("RAM stage: expected private rw,nosuid,nodev,noexec tmpfs with noswap")
    if any(other is not row and (other.devnum == devnum or other.target.startswith(target + "/")) for other in rows):
        raise ValueError("RAM stage: target has a submount or aliased filesystem")
    return row


def verify_ram_stage_fd(directory_fd, *, target):
    """Measure one held directory FD against this Linux mount namespace.

    Requires a dedicated, owner-only 0700 tmpfs mount root and kernel-visible
    noswap. Does not open a block device, mount, write, assert that another
    namespace does not hold a reference, or authorize normal startup. The
    caller owns the FD, keeps it open, and controls an isolated workspace with
    no path changes or automount during traversal.
    """
    check_mount_target(target)
    if type(directory_fd) is not int or directory_fd < 0:
        raise ValueError("RAM stage: expected a held directory FD")
    info = os.fstat(directory_fd)
    identity = info.st_dev, info.st_ino
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("RAM stage: expected owner-owned mode 0700 directory")
    flags = fcntl.fcntl(directory_fd, fcntl.F_GETFL)
    if flags & getattr(os, "O_PATH", 0) or (flags & os.O_ACCMODE) != os.O_RDONLY:
        raise ValueError("RAM stage: expected readable directory FD, not O_PATH")
    if linux_fs_magic(directory_fd) != TMPFS_MAGIC:
        raise ValueError("RAM stage: the open filesystem is not tmpfs")
    # Reject reported autofs ancestors or an absent mount before traversing
    # the named path. The workspace must not concurrently change topology.
    devnum = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
    first, (first_info,), before_namespace = sample_linux_mounts(directory_fd)
    before = check_ram_mount(first, first_info, first_info, target=target, devnum=devnum)
    with open_mount_target(target) as target_fd:
        mounted = os.fstat(target_fd)
        if identity != (mounted.st_dev, mounted.st_ino) or linux_fs_magic(target_fd) != TMPFS_MAGIC:
            raise ValueError("RAM stage: directory FD is not the mount target")
        raw, (fdinfo, target_info), namespace = sample_linux_mounts(directory_fd, target_fd)
    row = check_ram_mount(raw, fdinfo, target_info, target=target, devnum=devnum)
    if (before, before_namespace) != (row, namespace):
        raise ValueError("RAM stage: mount changed while checking")
    return RamStageEvidence(row, namespace, identity)

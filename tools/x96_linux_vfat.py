"""Inspect a VFAT mount created by a trusted caller from one held block FD."""
from dataclasses import dataclass
import fcntl
import os
import stat
from threading import get_native_id

from x96_block_fd import BlockFDEvidence, validate_block_fd
from x96_linux_mount_sample import linux_fs_magic, sample_linux_mounts
from x96_mount_evidence import (MountEvidence, _check_vfat_mount, check_mount_target,
                                check_mount_unchanged, open_mount_target,
                                parse_fd_mount_id, parse_mountinfo)

_MSDOS_SUPER_MAGIC = 0x4D44


@dataclass(frozen=True)
class LiveVFATMountEvidence:
    mount: MountEvidence
    namespace: tuple[int, int]
    block: BlockFDEvidence


def sample_fd_bound_vfat(selection, block_fd: int, directory_fd: int, *, target: str) -> LiveVFATMountEvidence:
    """Measure, do not mount or authorize; compare results across payload reads.

    The trusted caller owns a private, stable namespace and keeps both FDs
    open and unreplaced. It must resolve /proc/self/fd/<block_fd> on trusted
    procfs and mount from the thread-group leader that calls this function.
    The mountinfo source string alone is not provenance, and observations do
    not prevent a concurrent topology change.
    """
    if get_native_id() != os.getpid():
        raise ValueError("live VFAT: /proc/self/fd requires the thread-group leader")
    check_mount_target(target)
    block = validate_block_fd(selection, block_fd)
    if type(directory_fd) is not int or directory_fd < 0:
        raise ValueError("live VFAT: expected a held directory FD")
    directory = os.fstat(directory_fd)
    flags = fcntl.fcntl(directory_fd, fcntl.F_GETFL)
    if (not stat.S_ISDIR(directory.st_mode) or flags & getattr(os, "O_PATH", 0)
            or (flags & os.O_ACCMODE) != os.O_RDONLY or linux_fs_magic(directory_fd) != _MSDOS_SUPER_MAGIC):
        raise ValueError("live VFAT: expected a readable VFAT directory FD")
    fd_devnum = f"{os.major(directory.st_dev)}:{os.minor(directory.st_dev)}"

    def check(raw, fdinfo):
        rows = parse_mountinfo(raw)
        if any(row.fstype == "autofs" and (row.target in ("/", target) or target.startswith(row.target + "/"))
               for row in rows):
            raise ValueError("live VFAT: autofs is not allowed on the target path")
        return _check_vfat_mount(rows, fdinfo, target=target, source=f"/proc/self/fd/{block_fd}",
                                 devnum=block.devnum, fd_devnum=fd_devnum, disk_sequence=block.disk_sequence)

    raw, (fdinfo,), namespace = sample_linux_mounts(directory_fd)
    before = check(raw, fdinfo)
    with open_mount_target(target) as root_fd:
        root = os.fstat(root_fd)
        if (root.st_dev, root.st_ino) != (directory.st_dev, directory.st_ino):
            raise ValueError("live VFAT: directory FD is not the mount target")
        raw, (fdinfo, root_info), after_namespace = sample_linux_mounts(directory_fd, root_fd)
        if after_namespace != namespace or parse_fd_mount_id(root_info) != parse_fd_mount_id(fdinfo):
            raise ValueError("live VFAT: namespace or mount ID differs from the reopened target")
        check_mount_unchanged(before, check(raw, fdinfo))
    if validate_block_fd(selection, block_fd) != block:
        raise ValueError("live VFAT: block FD evidence changed while sampling")
    return LiveVFATMountEvidence(before, namespace, block)

"""Private, read-only VFAT mount lifecycle for the Linux boot fixture."""
from contextlib import contextmanager
import ctypes
import errno
import os
import stat
from threading import get_native_id

from x96_block_fd import validate_block_fd
from x96_linux_mount_sample import _libc_function, mount_source_for_block_fd, sample_linux_mounts
from x96_linux_vfat import sample_fd_bound_vfat
from x96_mount_evidence import check_mount_target, open_mount_target, parse_fd_mount_id, parse_mountinfo

_MOUNT_FLAGS = 1 | 2 | 4 | 8  # MS_RDONLY | MS_NOSUID | MS_NODEV | MS_NOEXEC


def _syscall_result(status, message):
    if status != 0:
        raise OSError(ctypes.get_errno() or errno.EIO, message)


def _mount_fat(source, target):
    mount = _libc_function("mount", (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                                    ctypes.c_ulong, ctypes.c_char_p), ctypes.c_int)
    _syscall_result(mount(os.fsencode(source), os.fsencode(target), b"vfat", _MOUNT_FLAGS, None),
                    "read-only VFAT mount failed")


def _unmount(target):
    unmount = _libc_function("umount2", (ctypes.c_char_p, ctypes.c_int), ctypes.c_int)
    _syscall_result(unmount(os.fsencode(target), 0), "normal VFAT unmount failed")


def _rows(namespace):
    raw, _, current = sample_linux_mounts()
    if current != namespace:
        raise ValueError("VFAT mount lifecycle: mount namespace changed")
    return parse_mountinfo(raw)


def _check_mount_slot(rows, target, devnum):
    for row in rows:
        ancestor = row.target in ("/", target) or target.startswith(row.target + "/")
        if ancestor and (row.fstype == "autofs" or row.optional):
            raise ValueError("VFAT mount lifecycle: target path is not private and free of autofs")
        if row.target == target or row.target.startswith(target + "/") or row.devnum == devnum:
            raise ValueError("VFAT mount lifecycle: target or source already mounted")


def _empty_slot(target, namespace):
    with open_mount_target(target) as fd:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700 or os.listdir(fd):
            raise ValueError("VFAT mount lifecycle: target must be an empty owner-only directory")
        _, (fdinfo,), current = sample_linux_mounts(fd)
        if current != namespace:
            raise ValueError("VFAT mount lifecycle: mount namespace changed")
        return info.st_dev, info.st_ino, parse_fd_mount_id(fdinfo)


@contextmanager
def mounted_vfat_fixture(selection, block_fd, *, target, outside_namespace):
    """Read from a held block FD; leave no successful result before normal unmount.

    The trusted caller supplies an already isolated, recursively private
    namespace and its measured outside identity. It owns both the namespace
    and target tree, with no concurrent topology changes or FD replacements.
    The yielded directory FD is borrowed, not for closure, retention or transfer.
    No raw device is opened by path, and no service is started.
    """
    if get_native_id() != os.getpid():
        raise ValueError("VFAT mount lifecycle requires the thread-group leader")
    check_mount_target(target)
    block = validate_block_fd(selection, block_fd)
    raw, _, namespace = sample_linux_mounts()
    if (type(outside_namespace) is not tuple or len(outside_namespace) != 2
            or any(type(number) is not int or number <= 0 for number in outside_namespace)
            or outside_namespace == namespace):
        raise ValueError("VFAT mount lifecycle requires an isolated mount namespace")
    _check_mount_slot(parse_mountinfo(raw), target, block.devnum)
    slot = _empty_slot(target, namespace)
    before = None
    with mount_source_for_block_fd(block_fd) as source:
        if validate_block_fd(selection, block_fd) != block:
            raise ValueError("VFAT mount lifecycle: block selection changed before mount")
        _mount_fat(source, target)
        try:
            with open_mount_target(target) as fd:
                before = sample_fd_bound_vfat(selection, block_fd, fd, target=target)
                if before.namespace != namespace or before.block != block:
                    raise ValueError("VFAT mount lifecycle: mounted source differs from preflight")
                yield fd
                if sample_fd_bound_vfat(selection, block_fd, fd, target=target) != before:
                    raise ValueError("VFAT mount lifecycle: source changed while reading")
        finally:
            # If initial evidence failed, leave cleanup to disposal of the private namespace.
            if before is None or before.namespace != namespace or before.block != block:
                raise ValueError("VFAT mount lifecycle: cannot identify own mount for cleanup")
            rows = _rows(namespace)
            at_target = [row for row in rows if row.target == target]
            if at_target != [before.mount.row] or any(row.target.startswith(target + "/") for row in rows):
                raise ValueError("VFAT mount lifecycle: cannot identify own mount for cleanup")
            _unmount(target)
            _check_mount_slot(_rows(namespace), target, block.devnum)
            if _empty_slot(target, namespace) != slot:
                raise ValueError("VFAT mount lifecycle: underlying target changed")
    if validate_block_fd(selection, block_fd) != block:
        raise ValueError("VFAT mount lifecycle: block selection changed after unmount")

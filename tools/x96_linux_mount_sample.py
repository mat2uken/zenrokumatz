"""Read live Linux mount evidence from procfs without opening any media."""
from contextlib import contextmanager, ExitStack
import ctypes
import errno
import os
import re
import stat
import sys
from threading import get_native_id

from x96_mount_evidence import MAX_FDINFO, MAX_MOUNTINFO


_PROC_SUPER_MAGIC = 0x9FA0
_NSFS_MAGIC = 0x6E736673
# Linux UAPI for both supported architectures: asm/unistd.h and linux/openat2.h.
_SYS_OPENAT2 = 437
_RESOLVE_NO_XDEV = 0x01
_RESOLVE_NO_SYMLINKS = 0x04


class _OpenHow(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ("flags", "mode", "resolve")]


def _require_linux_abi() -> None:
    if (sys.platform != "linux" or os.uname().machine not in ("aarch64", "x86_64")
            or ctypes.sizeof(ctypes.c_long) != 8 or ctypes.sizeof(ctypes.c_void_p) != 8
            or ctypes.sizeof(ctypes.c_int) != 4):
        raise OSError(errno.ENOTSUP, "mount sample requires Linux aarch64/x86_64 LP64")


def _require_fd_number(fd: int) -> None:
    if type(fd) is not int or not 0 <= fd < 2**31:
        raise OSError(errno.EBADF, "mount sample requires a nonnegative int FD")


def _libc_function(name, argtypes, restype):
    try:
        function = getattr(ctypes.CDLL(None, use_errno=True), name)
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, f"mount sample requires libc {name}") from exc
    function.argtypes = argtypes
    function.restype = restype
    return function


def linux_fs_magic(fd: int) -> int:
    """Return the native fstatfs filesystem magic for a held Linux FD, or raise OSError."""
    _require_linux_abi()
    _require_fd_number(fd)
    fstatfs = _libc_function("fstatfs", (ctypes.c_int, ctypes.POINTER(ctypes.c_long)), ctypes.c_int)
    # On both LP64 ABIs f_type is the first native long. Reserve more than a
    # full struct statfs with native alignment; do not interpret the other fields.
    storage = (ctypes.c_long * 32)()
    if fstatfs(fd, storage) != 0:
        raise OSError(ctypes.get_errno() or errno.EIO, "mount sample fstatfs failed")
    return storage[0]


def _open_proc(path: str, flags: int, *, dir_fd: int) -> int:
    # No ordinary descendant may be an overmount (even another procfs bind)
    # or traverse a symlink. O_PATH|O_NOFOLLOW can inspect the link itself.
    syscall = _libc_function("syscall", (ctypes.c_long,), ctypes.c_long)
    how = _OpenHow(flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0,
                   _RESOLVE_NO_XDEV | _RESOLVE_NO_SYMLINKS)
    fd = syscall(_SYS_OPENAT2, ctypes.c_int(dir_fd), ctypes.c_char_p(path.encode("ascii")),
                 ctypes.byref(how), ctypes.c_size_t(ctypes.sizeof(how)))
    if fd < 0:
        raise OSError(ctypes.get_errno() or errno.EIO, "mount sample procfs openat2 failed", path)
    return fd


@contextmanager
def _owned_fd(fd: int):
    try:
        yield fd
    finally:
        os.close(fd)


def _proc_link(path: str, *, dir_fd: int) -> str:
    with _owned_fd(_open_proc(path, os.O_PATH, dir_fd=dir_fd)) as link:
        return os.readlink("", dir_fd=link)


@contextmanager
def _mount_namespace(ns_dir: int):
    target = _proc_link("mnt", dir_fd=ns_dir)
    if not re.fullmatch(r"mnt:\[[1-9][0-9]*\]", target):
        raise OSError(errno.EIO, "mount sample expected the procfs mnt magic link")
    # Only follow this fixed magic link, from the verified procfs ns directory.
    # O_PATH avoids opening a device even if a concurrent overmount interferes.
    with _owned_fd(os.open("mnt", os.O_PATH | os.O_CLOEXEC, dir_fd=ns_dir)) as fd:
        info = os.fstat(fd)
        if (linux_fs_magic(fd) != _NSFS_MAGIC or not stat.S_ISREG(info.st_mode)
                or target != f"mnt:[{info.st_ino}]"):
            raise OSError(errno.ESTALE, "mount sample could not bind the mount namespace")
        yield info.st_dev, info.st_ino


def _read_report(name: str, limit: int, *, dir_fd: int, tabs: bool = False) -> str:
    data = bytearray()
    with _owned_fd(_open_proc(name, os.O_RDONLY | os.O_NONBLOCK, dir_fd=dir_fd)) as fd:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "mount sample expected a regular procfs report", name)
        while len(data) <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
    if len(data) > limit:
        raise OSError(errno.EFBIG, "mount sample procfs report exceeds byte limit", name)
    allowed_controls = (9, 10) if tabs else (10,)
    if not data.endswith(b"\n") or any(b < 32 and b not in allowed_controls or b == 127 for b in data):
        raise OSError(errno.EIO, "mount sample malformed procfs report", name)
    try:
        return data.decode("utf-8")
    except UnicodeError as exc:
        raise OSError(errno.EIO, "mount sample invalid UTF-8 procfs report", name) from exc


@contextmanager
def _current_proc_process():
    flags = os.O_PATH | os.O_DIRECTORY
    pid = str(os.getpid())
    with _owned_fd(os.open("/proc", flags | os.O_NOFOLLOW | os.O_CLOEXEC)) as proc:
        if linux_fs_magic(proc) != _PROC_SUPER_MAGIC:
            raise OSError(errno.ENODEV, "mount sample requires /proc to be procfs")
        if _proc_link("self", dir_fd=proc) != pid:
            raise OSError(errno.EIO, "mount sample /proc/self does not identify the current PID")
        with _owned_fd(_open_proc(pid, flags, dir_fd=proc)) as process:
            yield process


@contextmanager
def mount_source_for_block_fd(fd: int):
    """Check the procfs spelling of a held block FD for a private mount call."""
    _require_linux_abi()
    _require_fd_number(fd)
    if get_native_id() != os.getpid():
        raise ValueError("mount source requires the thread-group leader")
    expected = os.fstat(fd)
    if not stat.S_ISBLK(expected.st_mode):
        raise ValueError("mount source requires a block FD")
    with _current_proc_process() as process:
        with _owned_fd(_open_proc("fd", os.O_PATH | os.O_DIRECTORY, dir_fd=process)) as table:
            # Inspect the magic link without following a replacement mount or symlink.
            _proc_link(str(fd), dir_fd=table)
            with _owned_fd(os.open(str(fd), os.O_PATH | os.O_CLOEXEC, dir_fd=table)) as source:
                actual = os.fstat(source)
                if ((actual.st_dev, actual.st_ino, actual.st_rdev, actual.st_mode)
                        != (expected.st_dev, expected.st_ino, expected.st_rdev, expected.st_mode)):
                    raise OSError(errno.ESTALE, "proc mount source differs from the held block FD")
                # The caller keeps its descriptor and the namespace stable through mount(2).
                yield f"/proc/self/fd/{fd}"


def sample_linux_mounts(*fds: int) -> tuple[str, tuple[str, ...], tuple[int, int]]:
    """Return mountinfo, ordered fdinfo reports, and (st_dev, st_ino) of mnt ns.

    This is a bounded observation, not an atomic snapshot or a mount lease.
    The caller owns the supplied FDs and must keep them open and unreplaced.
    Reports are raw text; mount semantics are checked by x96_mount_evidence.
    Raise OSError on unsupported Linux ABI, insecure procfs access, or changes
    detected by the before/after observations.
    """
    _require_linux_abi()
    if not hasattr(os, "O_PATH"):
        raise OSError(errno.ENOTSUP, "mount sample requires Linux O_PATH")
    # Check before opening proc paths, which could otherwise claim a closed FD number.
    for fd in fds:
        _require_fd_number(fd)
        os.fstat(fd)
    dir_flags = os.O_PATH | os.O_DIRECTORY
    pid = str(os.getpid())
    tid = str(get_native_id())
    with ExitStack() as stack:
        process = stack.enter_context(_current_proc_process())
        # A non-leader can have a different file table or mount namespace.
        if tid != pid:
            process = stack.enter_context(_owned_fd(_open_proc(f"task/{tid}", dir_flags, dir_fd=process)))
        ns_dir = stack.enter_context(_owned_fd(_open_proc("ns", dir_flags, dir_fd=process)))
        before = stack.enter_context(_mount_namespace(ns_dir))  # Pin the inode until the final check.
        fd_dir = stack.enter_context(_owned_fd(_open_proc("fdinfo", dir_flags, dir_fd=process)))
        mounts = _read_report("mountinfo", MAX_MOUNTINFO, dir_fd=process)
        reports = tuple(_read_report(str(fd), MAX_FDINFO, dir_fd=fd_dir, tabs=True) for fd in fds)
        if _read_report("mountinfo", MAX_MOUNTINFO, dir_fd=process) != mounts:
            raise OSError(errno.ESTALE, "mount sample mountinfo changed while reading")
        with _mount_namespace(ns_dir) as after:
            if after != before:
                raise OSError(errno.ESTALE, "mount sample mount namespace changed while reading")
        return mounts, reports, before

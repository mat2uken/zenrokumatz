"""Reserve synthetic approval IDs in a caller-owned offline fixture directory."""
import fcntl
import hashlib
import os
import stat

from x96_operation_record import _approval_id


_MARKER_DOMAIN = b"x96-approval-fixture-ledger:v1\0"
# Some systems expose search/event-only descriptors with O_ACCMODE == O_RDONLY.
# O_SEARCH can include the unrelated O_DIRECTORY bit (macOS).
_NON_READ_FLAGS = (getattr(os, "O_PATH", 0) | getattr(os, "O_EVTONLY", 0)
                   | ((getattr(os, "O_SEARCH", 0) | getattr(os, "O_EXEC", 0))
                      & ~getattr(os, "O_DIRECTORY", 0)))


def consume_fixture_id(directory_fd: int, approval_id: str) -> None:
    """Reserve an ID once in this fixture directory; return after parent fsync.

    The caller must keep an ordinary read-only FD stable through duplication,
    and supply a trusted directory owned by the effective UID with mode 0700.
    This function uses and closes only its duplicate. An existing entry of any
    type raises FileExistsError; I/O errors propagate. If fsync fails, the
    marker is not removed; a retry on the same directory can still be rejected.

    This is offline fixture evidence, not authentication or authorization.
    It does not guarantee persistence on unsupported filesystems or through
    storage failures, or protect against a hostile directory owner, ACLs,
    backup restores, or replay against another ledger.
    """
    if type(directory_fd) is not int or directory_fd < 0:
        raise ValueError("fixture ledger: expected an open directory FD")
    if type(approval_id) is not str:
        raise ValueError("approval_id: expected a string")
    identity = _approval_id(approval_id, "approval_id").encode("ascii")
    marker = "consumed-" + hashlib.sha256(_MARKER_DOMAIN + identity).hexdigest()

    held = os.dup(directory_fd)
    try:
        info = os.fstat(held)
        if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
                or info.st_uid != os.geteuid()):
            raise ValueError("fixture ledger: expected a directory owned by the effective UID with mode 0700")
        flags = fcntl.fcntl(held, fcntl.F_GETFL)
        if flags & _NON_READ_FLAGS or (flags & os.O_ACCMODE) != os.O_RDONLY:
            raise ValueError("fixture ledger: expected an ordinary read-only directory FD")

        # Any prior marker (even a symlink, file, or incomplete directory)
        # is a refusal. No stat/lookup step, replacement, or rollback is needed.
        os.mkdir(marker, mode=0o700, dir_fd=held)
        os.fsync(held)
    finally:
        os.close(held)

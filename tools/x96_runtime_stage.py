"""Materialize a checked runtime configuration only in an explicit fixture directory."""
from contextlib import ExitStack
import os
import stat

STAGE = "runtime-fixture"
MARKER = "COMPLETE.fixture"
CAPS = {"network.json": 4096, "service.json": 4096, "card.json": 4096,
        "ssh-host-key": 4096, "ssh-authorized-keys": 16 * 1024}


def _create_file(directory_fd, name, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=directory_fd)
    with os.fdopen(fd, "wb") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def stage_runtime_fixture(directory_fd, files):
    """Write fixed, private files; never open media, mount, or activate anything.

    The caller owns a private disposable fixture directory FD and a checked
    files dictionary. This function never replaces an existing stage. On error
    its incomplete directory is left private for diagnosis. The caller must
    ensure the destination is disposable; ownership does not prove it is RAM.
    This marker is an in-process fixture result, not crash-durable or a live gate.
    """
    return _stage_fixture(directory_fd, files)


def stage_runtime_ram_fixture(directory_fd, files, *, mount_target):
    """Stage only in a caller-owned test tmpfs; require RAM proof before and after writes."""
    from x96_ram_evidence import verify_ram_stage_fd

    return _stage_fixture(directory_fd, files, check=lambda fd: verify_ram_stage_fd(fd, target=mount_target))


def _stage_fixture(directory_fd, files, *, check=None):
    if type(directory_fd) is not int or directory_fd < 0:
        raise ValueError("runtime fixture requires an open directory FD")
    if type(files) is not dict or files.keys() != CAPS.keys():
        raise ValueError("runtime fixture has missing or unsupported file roles")
    checked = dict(files)
    for name, limit in CAPS.items():
        data = checked[name]
        if type(data) is not bytes or not 1 <= len(data) <= limit:
            raise ValueError("runtime fixture requires bounded bytes for each file")
    with ExitStack() as held:
        root = os.dup(directory_fd)
        held.callback(os.close, root)
        info = os.fstat(root)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("runtime fixture directory must be caller-owned and mode 0700")
        before = check(root) if check is not None else None
        # Atomically reserve a fixed name. A symlink, old complete stage or
        # incomplete one must never be overwritten or automatically removed.
        os.mkdir(STAGE, 0o700, dir_fd=root)
        listed = os.stat(STAGE, dir_fd=root, follow_symlinks=False)
        stage = os.open(STAGE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        held.callback(os.close, stage)
        opened = os.fstat(stage)
        if ((opened.st_dev, opened.st_ino) != (listed.st_dev, listed.st_ino)
                or opened.st_dev != info.st_dev or opened.st_uid != os.geteuid()):
            raise ValueError("runtime fixture stage changed before opening")
        os.fchmod(stage, 0o700)
        for name in CAPS:
            _create_file(stage, name, checked[name])
        os.fsync(stage)
        if check is not None and check(root) != before:
            raise ValueError("RAM stage: destination evidence changed during staging")
        # mkdir publishes a single empty marker without opening another FD.
        # This does not certify crash durability or permit a service to start.
        os.mkdir(MARKER, 0o700, dir_fd=stage)
    return {"fixture_directory": STAGE, "file_count": len(CAPS), "boot_authorized": False,
            "write_authorized": False, "service_start_authorized": False}

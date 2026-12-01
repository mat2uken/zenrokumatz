"""Read pinned private inputs and bound local ffprobe subprocess output."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import selectors
import subprocess
import tempfile
import time

from x96_artifacts import MIB, SHA, open_regular, regular
from x96_fleet import match


@contextmanager
def pinned_regular_snapshot(path, pin, *, low, high, label):
    match(pin, SHA, f"independent {label} SHA-256")
    try:
        source = open_regular(regular(path))
    except (OSError, ValueError):
        raise ValueError(f"expected regular file for the {label} copy") from None
    # Buffered seek could leave the actual FD offset ahead of Python's.
    with source, tempfile.TemporaryFile(buffering=0) as snapshot:
        size = os.fstat(source.fileno()).st_size
        if not low <= size <= high:
            raise ValueError(f"{label} copy outside the offline size limit")
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            block = source.read(min(MIB, remaining))
            if not block:
                raise ValueError(f"{label} copy changed size while copying")
            digest.update(block)
            if snapshot.write(block) != len(block):
                raise ValueError(f"could not copy the complete {label} copy")
            remaining -= len(block)
        if source.read(1):
            raise ValueError(f"{label} copy changed size while copying")
        if digest.hexdigest() != pin:
            raise ValueError(f"{label} copy differs from independent {label} SHA-256")
        snapshot.seek(0)
        yield snapshot, size


def run_fd_probe(snapshot, ffprobe, options, *, timeout, limit):
    """Use seekable FD input and a fixed caller-supplied demuxer/profile."""
    args = ["-v", "error", "-protocol_whitelist", "fd", "-max_alloc", str(64 * MIB), *options]
    return run_offline_probe(snapshot, ffprobe, args, label="ffprobe", timeout=timeout, limit=limit)


def run_offline_probe(snapshot, executable, options, *, label, timeout, limit):
    """Pass only a seekable private snapshot to a trusted local diagnostic."""
    path = Path(executable)
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f"a trusted absolute {label} executable is required")
    args = [str(path), *options]
    snapshot.seek(0)
    deadline = time.monotonic() + timeout
    output = bytearray()
    with (subprocess.Popen(args, stdin=snapshot, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           cwd="/", env={"LC_ALL": "C"}) as process, selectors.DefaultSelector() as pipes):
        pipes.register(process.stdout, selectors.EVENT_READ)
        pipes.register(process.stderr, selectors.EVENT_READ)
        try:
            while pipes.get_map():
                wait = deadline - time.monotonic()
                if wait <= 0 or not (readable := pipes.select(wait)):
                    raise ValueError(f"{label} exceeded the offline time limit")
                for key, _ in readable:
                    chunk = os.read(key.fd, 4096)
                    if not chunk:
                        pipes.unregister(key.fileobj)
                    elif key.fileobj is process.stderr:
                        raise ValueError(f"{label} reported a decode or input error")
                    else:
                        output.extend(chunk)
                        if len(output) > limit:
                            raise ValueError(f"{label} report exceeded the size limit")
            if process.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise ValueError(f"{label} did not complete successfully")
        except subprocess.TimeoutExpired:
            raise ValueError(f"{label} exceeded the offline time limit") from None
        finally:
            if process.poll() is None:
                process.kill()
    return bytes(output)

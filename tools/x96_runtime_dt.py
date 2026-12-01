"""Check registered X96 DT semantics in a saved Linux sysfs tree."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import stat
import struct


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
_MAX_DT_ENTRIES = 32768
_MAX_DT_DEPTH = 32
_DT = ("firmware", "devicetree", "base")
_SOC = ("soc",)
_VDEC = (*_SOC, "video-decoder@ff620000")
_USB = (*_SOC, "usb@ffe09000")
_DWC3 = (*_USB, "usb@ff500000")
_USB_COMPAT = b"amlogic,meson-g12a-usb-ctrl"
_DWC3_COMPAT = b"snps,dwc3"
_VDEC_COMPAT = rb"amlogic,[a-z0-9-]+-vdec"
# Register windows shared by the three approved DTBs (two address/size cells).
_MMIO = {
    _VDEC: struct.pack(">QQQQ", 0xff620000, 0x10000, 0xffd0e180, 0xe4),
    _USB: struct.pack(">QQ", 0xffe09000, 0xa0),
    _DWC3: struct.pack(">QQ", 0xff500000, 0x100000),
}


@contextmanager
def _directory(name, parent=None):
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _read(fd, name, limit):
    """Read one direct, regular property; None means the name is absent."""
    try:
        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError("DT property is not a regular file")
    with os.fdopen(os.open(name, _FILE_FLAGS, dir_fd=fd), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("DT property changed type")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("DT property is oversized")
    return data


def _strings(fd, name, limit):
    raw = _read(fd, name, limit)
    if raw is None:
        return ()
    if not re.fullmatch(rb"(?:[ -~]+\x00)+", raw):
        raise ValueError("malformed DT string list")
    return tuple(raw[:-1].split(b"\x00"))


def _enabled(fd):
    # Linux OF accepts missing status, or exactly "okay" or "ok".
    return _read(fd, "status", 5) in (None, b"okay\x00", b"ok\x00")


def _walk(root):
    """Yield pinned node FDs under one shared entry and depth budget."""
    count = 0

    def visit(fd, path):
        nonlocal count
        yield path, fd
        with os.scandir(fd) as entries:
            for entry in entries:
                count += 1
                if count > _MAX_DT_ENTRIES:
                    raise ValueError("DT entry limit exceeded")
                if entry.is_dir(follow_symlinks=False):
                    if len(path) == _MAX_DT_DEPTH:
                        raise ValueError("DT depth limit exceeded")
                    with _directory(entry.name, fd) as child:
                        yield from visit(child, (*path, entry.name))
                elif not entry.is_file(follow_symlinks=False):
                    raise ValueError("unexpected entry in DT")

    yield from visit(root, ())


def _check(root, model, memory, vdec):
    if (_strings(root, "model", 129) != (model,)
            or _read(root, "#address-cells", 4) != struct.pack(">I", 2)
            or _read(root, "#size-cells", 4) != struct.pack(">I", 2)):
        return False
    with closing(_walk(root)) as nodes:
        return _check_nodes(nodes, memory, vdec)


def _check_nodes(nodes, memory, vdec):
    found = set()
    for path, fd in nodes:
        if path in ((), _SOC) and not _enabled(fd):
            # These are the fixed ancestors of the required nodes.
            return False
        compatibles = _strings(fd, "compatible", 1024)
        # Linux sysfs can suffix a duplicate name with #N. Neither alternate
        # instances of the controller nor collisions at its address are valid.
        name = path[-1].partition("#")[0] if path else ""
        if path in (_SOC, _USB):
            if (_read(fd, "#address-cells", 4) != struct.pack(">I", 2)
                    or _read(fd, "#size-cells", 4) != struct.pack(">I", 2)
                    or _read(fd, "ranges", 0) != b""):
                return False
        if path in _MMIO and _read(fd, "reg", len(_MMIO[path])) != _MMIO[path]:
            return False
        if len(path) == 1:
            if name == "chosen" and (path != ("chosen",)
                                     or _read(fd, "linux,usable-memory-range", 16) is not None):
                return False
            device_type = _strings(fd, "device_type", 128)
            if name == "memory" or name.startswith("memory@") or b"memory" in device_type:
                if ("memory" in found or path not in (("memory",), ("memory@0",))
                        or device_type != (b"memory",) or not _enabled(fd)
                        or _read(fd, "reg", 16) != memory
                        or _read(fd, "linux,usable-memory", 16) not in (None, memory)):
                    return False
                found.add("memory")
        if name == _VDEC[-1] or any(re.fullmatch(_VDEC_COMPAT, c) for c in compatibles):
            if path != _VDEC or compatibles != (vdec,) or not _enabled(fd):
                return False
            found.add(_VDEC)
        for node, compatible in ((_USB, _USB_COMPAT), (_DWC3, _DWC3_COMPAT)):
            if name == node[-1] or compatible in compatibles:
                if (path != node or compatibles != (compatible,) or not _enabled(fd)
                        or _read(fd, "dr_mode", 5) != b"host\x00"):
                    return False
                found.add(node)
    return found == {"memory", _VDEC, _USB, _DWC3}


def check_runtime_dt(sys_root: Path, board: dict) -> dict | None:
    """Return redacted DT evidence, or None on any unregistered observation.

    sys_root is the caller-supplied root of an immutable saved /sys tree.
    Compare memory exactly: unknown U-Boot mutations are not accepted. USB
    host mode in the DT does not prove that Linux enrolled an XHCI driver or
    detected any device. The SM1 root compatible can still name G12A.
    """
    try:
        model, vdec, memory = board["dt_model"], board["vdec"], board["memory"]
        if (not isinstance(model, str) or not re.fullmatch(r"[ -~]{1,128}", model)
                or not isinstance(vdec, str) or not re.fullmatch(_VDEC_COMPAT, vdec.encode("ascii"))
                or not isinstance(memory, list) or len(memory) != 2
                or any(type(cell) is not int for cell in memory)
                or not 0 <= memory[0] < 2**64 or not 0 < memory[1] < 2**64
                or memory[0] + memory[1] > 2**64):
            return None
        with (_directory(sys_root) as sysfd,
              _directory(_DT[0], sysfd) as firmware,
              _directory(_DT[1], firmware) as devicetree,
              _directory(_DT[2], devicetree) as base):
            if _check(base, model.encode("ascii"), struct.pack(">QQ", *memory), vdec.encode("ascii")):
                return {"dt_model": model, "memory": list(memory), "vdec": vdec, "usb_host": True}
    except (KeyError, OSError, TypeError, ValueError):
        # Do not relay caller paths or raw property bytes into gate evidence.
        pass
    return None

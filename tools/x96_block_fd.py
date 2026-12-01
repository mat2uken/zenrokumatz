"""Bind a caller-owned, read-only Linux block FD to a collected boot selection."""
from dataclasses import dataclass
import fcntl
import os
import stat
import struct
import sys

from x96_boot_observation import LinuxBootSelection


# Linux v6.18.62 UAPI (AArch64 and x86-64 LP64):
# https://github.com/gregkh/linux/blob/v6.18.62/include/uapi/linux/fs.h#L285-L299
# https://github.com/gregkh/linux/blob/v6.18.62/include/uapi/asm-generic/ioctl.h
# _IOR(0x12, 128, __u64) and _IOR(0x12, 114, size_t), respectively.
# block/ioctl.c returns a native-endian u64 for both, including on a partition.
_BLKGETDISKSEQ = 0x80081280
_BLKGETSIZE64 = 0x80081272
_U64 = struct.Struct("=Q")
_SECTOR_BYTES = 512


@dataclass(frozen=True)
class BlockFDEvidence:
    """A device identity and partition size checked on the supplied FD."""

    device: str
    devnum: str
    disk_sequence: int
    size_bytes: int


def _require_linux_abi() -> None:
    if (sys.platform != "linux" or os.uname().machine not in ("aarch64", "x86_64")
            or struct.calcsize("@N") != 8 or not hasattr(os, "O_PATH")):
        raise ValueError("block FD: requires the Linux arm64/amd64 LP64 ABI")


def _expected_size(selection: LinuxBootSelection) -> int:
    if not isinstance(selection, LinuxBootSelection):
        raise ValueError("block FD: expected a LinuxBootSelection")
    if (not isinstance(selection.device, str) or not selection.device
            or not isinstance(selection.devnum, str) or not selection.devnum):
        raise ValueError("block FD: invalid selection device or devnum")
    if type(selection.disk_sequence) is not int or not 1 <= selection.disk_sequence < 2**64:
        raise ValueError("block FD: invalid selection disk sequence")

    # Join both selected keys against the recorded partitions. A duplicate or
    # conflicting device/devnum is ambiguous even if another row matches both.
    observed = selection.observation
    parents = observed.get("parents") if isinstance(observed, dict) else None
    if not isinstance(parents, list):
        raise ValueError("block FD: invalid selection parents")
    matching = []
    for parent in parents:
        partitions = parent.get("partitions") if isinstance(parent, dict) else None
        if not isinstance(partitions, list):
            raise ValueError("block FD: invalid selection partitions")
        for part in partitions:
            if not isinstance(part, dict):
                raise ValueError("block FD: invalid selection partition")
            if part.get("device") == selection.device or part.get("devnum") == selection.devnum:
                matching.append(part)
    if (len(matching) != 1 or matching[0].get("device") != selection.device
            or matching[0].get("devnum") != selection.devnum):
        raise ValueError("block FD: expected one observed partition matching device and devnum")
    sectors = matching[0].get("sectors")
    if type(sectors) is not int or not 1 <= sectors <= (2**64 - 1) // _SECTOR_BYTES:
        raise ValueError("block FD: invalid selection partition sectors")
    return sectors * _SECTOR_BYTES


def _read_u64(fd: int, request: int, name: str) -> int:
    result = bytearray(_U64.size)
    try:
        status = fcntl.ioctl(fd, request, result, True)
    except OSError as exc:
        raise ValueError(f"block FD: {name} failed") from exc
    if status != 0:
        raise ValueError(f"block FD: {name} returned an unexpected status")
    return _U64.unpack(result)[0]


def validate_block_fd(selection: LinuxBootSelection, fd: int) -> BlockFDEvidence:
    """Check an already-open FD against the collector selection, or raise ValueError.

    The caller must keep the FD open (no concurrent close or replacement) and
    keep the selection unchanged; this function neither opens nor closes any FD.
    This is a point-in-time check, not a lease, a check of contents, or mount
    authorization. Never substitute a new open of the reported path for this FD.
    """
    _require_linux_abi()
    expected_size = _expected_size(selection)
    if type(fd) is not int or fd < 0:
        raise ValueError("block FD: expected a non-negative integer FD")
    try:
        info = os.fstat(fd)
        if not stat.S_ISBLK(info.st_mode):
            raise ValueError("block FD: FD is not a block device")
        devnum = f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
        if devnum != selection.devnum:
            raise ValueError("block FD: FD device number differs from the selection")
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    except (OSError, OverflowError) as exc:
        raise ValueError("block FD: cannot inspect FD") from exc
    if flags & os.O_PATH or (flags & os.O_ACCMODE) != os.O_RDONLY:
        raise ValueError("block FD: FD must be open for reading only (not O_PATH)")

    sequence = _read_u64(fd, _BLKGETDISKSEQ, "BLKGETDISKSEQ")
    if sequence != selection.disk_sequence:
        raise ValueError("block FD: disk sequence differs from the selection")
    size_bytes = _read_u64(fd, _BLKGETSIZE64, "BLKGETSIZE64")
    if size_bytes != expected_size:
        raise ValueError("block FD: byte size differs from the selected partition")
    if _read_u64(fd, _BLKGETDISKSEQ, "BLKGETDISKSEQ") != sequence:
        raise ValueError("block FD: disk sequence changed while checking the partition")
    return BlockFDEvidence(selection.device, devnum, sequence, size_bytes)

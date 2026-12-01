"""Derive performance observations from saved Linux /proc snapshots only."""
import re


MAX_STAT_BYTES = 1024 * 1024
MAX_MEMINFO_BYTES = 64 * 1024
_UINT64_MAX = (1 << 64) - 1
_NON_PROC_ASCII = re.compile(rb"[^\x09\x0a\x20-\x7e]")
_DECIMAL = re.compile(rb"[0-9]{1,20}")
_CPU_KEY = re.compile(rb"[ \t]*cpu(?=[ \t]|$)")
_MEM_KEY = re.compile(rb"[ \t]*MemAvailable(?=[ \t:]|$)")
_MEM_ROW = re.compile(rb"[ \t]*MemAvailable:[ \t]+([0-9]{1,20})[ \t]+kB[ \t]*")


def _bounded_lines(data, limit, name):
    if not isinstance(data, bytes) or not 0 < len(data) <= limit:
        raise ValueError(f"{name}: expected bounded, nonempty bytes")
    if _NON_PROC_ASCII.search(data):
        raise ValueError(f"{name}: invalid ASCII")
    return data.split(b"\n")


def _unique_row(data, limit, key, name):
    row = None
    for line in _bounded_lines(data, limit, name):
        if key.match(line):
            if row is not None:
                raise ValueError(f"{name}: duplicate target row")
            row = line
    if row is None:
        raise ValueError(f"{name}: missing target row")
    return row


def _uint64(field, name):
    if not _DECIMAL.fullmatch(field):
        raise ValueError(f"{name}: invalid unsigned decimal")
    value = int(field)
    if value > _UINT64_MAX:
        raise ValueError(f"{name}: unsigned decimal out of range")
    return value


def _cpu_counters(data):
    name = "stat cpu"
    row = _unique_row(data, MAX_STAT_BYTES, _CPU_KEY, name)
    fields = row.split(None, 11)[1:]
    if not 8 <= len(fields) <= 10:
        raise ValueError("stat cpu: expected eight to ten counters")
    counters = tuple(_uint64(field, name) for field in fields)
    # Linux includes guest and guest_nice in user and nice, respectively.
    if any(guest > parent for guest, parent in zip(counters[8:], counters[:2])):
        raise ValueError("stat cpu: guest counter exceeds parent counter")
    return counters


def _mem_available(data):
    name = "meminfo MemAvailable"
    row = _unique_row(data, MAX_MEMINFO_BYTES, _MEM_KEY, name)
    match = _MEM_ROW.fullmatch(row)
    if not match:
        raise ValueError("meminfo MemAvailable: expected a decimal value in kB")
    # Linux clamps a negative estimate to zero; it is real evidence.
    return _uint64(match[1], name)


def proc_sample(before_stat: bytes, after_stat: bytes, after_meminfo: bytes) -> dict:
    """Return integer CPU basis points and available memory in KiB.

    The stat inputs must have the same counter layout. Invalid or unusable
    snapshots raise ValueError. The caller supplies the sampling window;
    these snapshots do not prove its wall-clock duration.
    """
    before = _cpu_counters(before_stat)
    after = _cpu_counters(after_stat)
    if len(before) != len(after):
        raise ValueError("stat cpu: counter layout changed")
    deltas = tuple(end - start for start, end in zip(before, after))
    if any(delta < 0 for delta in deltas):
        raise ValueError("stat cpu: counter went backward")
    total = sum(deltas[:8])
    if total == 0:
        raise ValueError("stat cpu: no CPU time elapsed")
    used = total - deltas[3] - deltas[4]  # Idle and iowait are both unused.
    cpu_bp = (used * 10_000 + total // 2) // total  # Nearest, half up.
    return {"cpu_bp": cpu_bp, "mem_kib": _mem_available(after_meminfo)}

"""Inspect a local post-descrambling 188-byte TS copy; never tune or edit it."""
from pathlib import Path

from x96_artifacts import MIB
from x96_eit_evidence import MAX_UNIX_MS, read_eit_evidence
from x96_fleet import get_unit, number
from x96_offline_probe import pinned_regular_snapshot, run_fd_probe
from x96_ts_program import select_ts_program

PACKET = 188
MAX_BYTES = 32 * MIB
MAX_REPORT = 128 * 1024
PROBE_TIMEOUT = 30


def _check_packets(snapshot, size):
    if size % PACKET:
        raise ValueError("TS copy is not a whole number of 188-byte packets")
    while chunk := snapshot.read(PACKET * 2048):
        count = len(chunk) // PACKET
        if chunk[::PACKET] != b"\x47" * count:
            raise ValueError("TS copy has an invalid 188-byte packet boundary")


def check_ts_copy(fleet, unit_id, ts: Path, *, ts_sha256: str, ffprobe: Path,
                  eit_watch: Path | None = None, at_ms: int | None = None) -> dict:
    """Select only the target SID from ffprobe's report of the copied bytes.

    The caller supplies a trusted ffprobe and a separately pinned, local copy
    of an already descrambled TS. No tuner, network, decryptor, editor or
    encoder is invoked. Optional EIT evidence uses the same private file at
    an explicit time. It cannot prove capture origin, stable mappings over a
    long live stream, audio language, or a corresponding NAS recording.
    """
    unit = get_unit(fleet, unit_id)
    if (eit_watch is None) != (at_ms is None):
        raise ValueError("EIT probe and Unix timestamp must be supplied together")
    if at_ms is not None:
        number(at_ms, 1, MAX_UNIX_MS, "EIT Unix milliseconds")
    with pinned_regular_snapshot(ts, ts_sha256, low=PACKET * 3, high=MAX_BYTES, label="TS") as (snapshot, size):
        _check_packets(snapshot, size)
        options = ["-format_whitelist", "mpegts", "-f", "mpegts", "-skip_unknown_pmt", "1",
                   "-max_streams", "64", "-probesize", str(MAX_BYTES), "-analyzeduration", "6000000",
                   "-fd", "0", "-i", "fd:", "-show_entries",
                   "program=program_id,pmt_pid,pcr_pid:program_stream=index,id,codec_type,codec_name,width,height,channels",
                   "-of", "json"]
        report = run_fd_probe(snapshot, ffprobe, options, timeout=PROBE_TIMEOUT, limit=MAX_REPORT)
        result = select_ts_program(fleet, unit_id, report)
        if eit_watch is not None:
            result["eit"] = read_eit_evidence(snapshot, eit_watch, at_ms, result, fleet["services"][unit["service"]])
    return {**result, "ts_sha256": ts_sha256, "launch_authorized": False, "write_authorized": False}

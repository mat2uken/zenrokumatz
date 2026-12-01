"""Check stated recording coverage from a pinned, offline evidence report."""
import hashlib

from x96_artifacts import SHA
from x96_boot import parse_object
from x96_fleet import fields, get_unit, match, number, validate_fleet

MAX_BACKUP_REPORT = 1 << 20
MAX_PARTS = 512
MAX_UNIX_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
MAX_OVERLAP_MS = 3_600_000
_RECORDER = r"[a-z0-9][a-z0-9-]{0,47}"
_PART = ("start_ms", "end_ms", "sid", "network_id", "channel", "copy_sha256")


def _parts(source, recorder, service, seen):
    fields(source, ("recorder", "parts"), "backup report source")
    if source["recorder"] != recorder:
        raise ValueError("backup report: recorder differs from expected source")
    raw = source["parts"]
    if type(raw) is not list or not 1 <= len(raw) <= MAX_PARTS:
        raise ValueError("backup report: expected a bounded parts list")
    intervals = []
    pending_end = 0
    for item in raw:
        part = fields(item, _PART, "backup report part")
        start = number(part["start_ms"], 1, MAX_UNIX_MS, "part start time")
        end = number(part["end_ms"], 1, MAX_UNIX_MS, "part end time")
        if not pending_end <= start < end:
            raise ValueError("backup report: parts overlap, are out of order, or have zero length")
        for key in ("sid", "network_id"):
            if type(part[key]) is not int or part[key] != service[key]:
                raise ValueError("backup report: part station identity mismatch")
        if part["channel"] != service["channel"]:
            raise ValueError("backup report: part channel mismatch")
        digest = match(part["copy_sha256"], SHA, "part copy SHA-256")
        if digest in seen:
            raise ValueError("backup report: a pinned copy is used more than once")
        seen.add(digest)
        intervals.append((start, end))
        pending_end = end
    return intervals


def _covers(intervals, start, end):
    """Return whether sorted disjoint half-open intervals cover every required ms."""
    cursor = start
    for left, right in intervals:
        if right <= cursor:
            continue
        if left > cursor:
            return False
        cursor = right
        if cursor >= end:
            return True
    return False


def check_backup_coverage(fleet, unit_id, raw: bytes, *, report_sha256, window_start_ms, window_end_ms,
                          overlap_ms, alternate_recorder):
    """Compare a completed fixture with an independently specified maintenance window.

    Report intervals must be sorted, non-overlapping, half-open Unix ms. The
    same source cannot stand in for both recordings, and no other fleet unit
    is available as a substitute. Caller assigns the recorder, window,
    overlap and report pin; this function neither opens media copies nor
    establishes station authenticity, clocks, source independence, no-drop
    recording, actual continuity, CM handoff or permission to change a unit.
    """
    unit = get_unit(validate_fleet(fleet), unit_id)
    service = fleet["services"][unit["service"]]
    match(alternate_recorder, _RECORDER, "expected alternate recorder")
    fleet_recorders = set(fleet["units"]) | {row["hostname"] for row in fleet["units"].values()}
    if alternate_recorder in fleet_recorders:
        raise ValueError("backup report: a fleet unit cannot act as the alternate")
    overlap = number(overlap_ms, 1, MAX_OVERLAP_MS, "handoff overlap ms")
    start = number(window_start_ms, 1 + overlap, MAX_UNIX_MS, "window start ms")
    end = number(window_end_ms, start + 1, MAX_UNIX_MS - overlap, "window end ms")
    match(report_sha256, SHA, "independent backup report SHA-256")
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_BACKUP_REPORT:
        raise ValueError("backup report: expected bounded UTF-8 JSON bytes")
    if hashlib.sha256(raw).hexdigest() != report_sha256:
        raise ValueError("backup report: independent SHA-256 mismatch")
    try:
        report = parse_object(raw, "backup report")
    except ValueError:
        raise ValueError("backup report: malformed UTF-8 JSON or duplicate fields") from None
    fields(report, ("schema", "unit", "primary", "alternate"), "backup report")
    number(report["schema"], 1, 1, "backup report schema")
    if report["unit"] != unit_id:
        raise ValueError("backup report: target unit mismatch")
    copies = set()
    primary = _parts(report["primary"], unit_id, service, copies)
    alternate = _parts(report["alternate"], alternate_recorder, service, copies)
    pre, post = start - overlap, end + overlap
    before = _covers(primary, pre, start)
    after = _covers(primary, end, post)
    continuous = _covers(alternate, pre, post)
    return {"unit": unit_id, "sid": service["sid"], "network_id": service["network_id"],
            "window_start_ms": start, "window_end_ms": end, "overlap_ms": overlap,
            "coverage_passed": before and after and continuous, "alternate_continuous": continuous,
            "primary_before_overlap": before, "primary_after_overlap": after,
            "write_authorized": False, "boot_authorized": False, "promote_authorized": False,
            "scope": "stated offline intervals only; no proof of sources, recordings, or operational permission"}

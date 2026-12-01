"""Bind numeric EIT evidence to the A/V selection from the same TS snapshot."""
from x96_boot import parse_object
from x96_fleet import fields, number
from x96_offline_probe import run_offline_probe

MAX_UNIX_MS = 253402300799999  # 9999-12-31 UTC, far beyond the EIT MJD range.
MAX_REPORT = 1024
FIELDS = ("service_id", "pmt_pid", "network_id", "ts_id", "event_id")


def check_eit_report(raw, selected, service):
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_REPORT:
        raise ValueError("expected a bounded EIT report")
    row = fields(parse_object(raw, "EIT report"), FIELDS, "EIT report")
    for field in FIELDS:
        low, high = (0x20, 0x1ffe) if field == "pmt_pid" else (1, 65535)
        number(row[field], low, high, f"EIT {field}")
    if (row["service_id"], row["pmt_pid"], row["network_id"]) != (
            selected["sid"], selected["pmt_pid"], service["network_id"]):
        raise ValueError("EIT service, PMT or network differs from the selected service")
    if "tsid" in service and row["ts_id"] != service["tsid"]:
        raise ValueError("EIT transport stream ID differs from the inventory")
    return row


def read_eit_evidence(snapshot, eit_watch, at_ms, selected, service):
    when = number(at_ms, 1, MAX_UNIX_MS, "EIT Unix milliseconds")
    raw = run_offline_probe(snapshot, eit_watch,
                            ["--inspect-service", str(selected["sid"]), "--at-ms", str(when)],
                            label="eit_watch", timeout=30, limit=MAX_REPORT)
    return {**check_eit_report(raw, selected, service), "at_ms": when}

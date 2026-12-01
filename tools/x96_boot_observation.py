"""Check caller-supplied early-boot evidence without collecting it or opening media.

An observation is a report, not proof of who supplied it or of what is on
disk. This check does not verify the manifest pin or authorize a mount.
"""
from dataclasses import dataclass
import re

from x96_fleet import UNIT, USB_ID, fields, get_unit, match, number
from x96_media_geometry import FAT_SECTORS as _BOOT_SECTORS, PARTITION_START as _BOOT_START


_HANDOFF = {
    "unit": UNIT,
    "release": r"[a-z0-9][a-z0-9.-]{0,63}",
    "aml_dt": r"[A-Za-z0-9_]{1,80}",
    "manifest_sha256": r"[0-9a-f]{64}",
}
_ARG = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_.-]*)(?:=([A-Za-z0-9_./:,+=%@\[\]-]+))?")
_OPTIONAL = {"console": "ttyAML0,115200n8", "earlycon": None, "panic": "0"}
_OBSERVATION = ("schema", "root_fs", "swap_devices", "soc", "model", "mac",
                "phy_id", "tuners", "parents")
_PARTITION = ("device", "devnum", "index", "fat_id", "fstype", "start_sectors", "sectors")
_FAT_ID = r"[0-9A-F]{4}-[0-9A-F]{4}"
_MAX_SECTORS = 2**63 - 1


@dataclass(frozen=True)
class LinuxBootSelection:
    """A partition and its generation captured together by the collector."""
    observation: dict
    device: str
    devnum: str
    disk_sequence: int


def parse_handoff(cmdline):
    """Read the controlled, unquoted ASCII cmdline (optionally one procfs LF)."""
    if not isinstance(cmdline, str):
        raise ValueError("cmdline: expected text")
    if cmdline.endswith("\n"):
        cmdline = cmdline[:-1]
    out = {}
    rdinit = False
    optional_seen = set()
    for token in cmdline.split(" "):
        if not token:
            continue
        arg = _ARG.fullmatch(token)
        # No quotes, escapes, controls, or -- switch to init arguments.
        if arg is None:
            raise ValueError("cmdline: unsupported argument syntax")
        key, value = arg.groups()
        if key in ("root", "init"):
            raise ValueError("cmdline: alternate root or init")
        if key == "rdinit":
            if rdinit or value != "/init":
                raise ValueError("cmdline: expected exactly one rdinit=/init")
            rdinit = True
        elif key.startswith("x96."):
            name = key[4:]
            if name not in _HANDOFF or name in out:
                raise ValueError("cmdline: unknown or duplicate x96 argument")
            out[name] = match(value, _HANDOFF[name], f"cmdline.{key}")
        elif key not in _OPTIONAL or _OPTIONAL[key] != value or key in optional_seen:
            raise ValueError("cmdline: unsupported or duplicate kernel argument")
        else:
            optional_seen.add(key)
    if not rdinit:
        raise ValueError("cmdline: missing rdinit=/init")
    return fields(out, _HANDOFF, "cmdline handoff")


def _array(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label}: expected array")
    return value


def _check_partition(part, parent, label):
    fields(part, _PARTITION, label)
    index = number(part["index"], 1, 2**20 - 1, f"{label}.index")
    separator = "p" if parent["kind"] == "sd" else ""
    if part["device"] != f"{parent['device']}{separator}{index}":
        raise ValueError(f"{label}: device does not match its physical parent and index")
    devnum = match(part["devnum"], r"[1-9][0-9]{0,3}:(?:0|[1-9][0-9]{0,6})", f"{label}.devnum")
    major, minor = map(int, devnum.split(":"))
    number(major, 1, 2**12 - 1, f"{label}.major")
    number(minor, 0, 2**20 - 1, f"{label}.minor")
    fstype = match(part["fstype"], r"[a-z0-9][a-z0-9._+-]{0,31}", f"{label}.fstype")
    if fstype == "vfat" or part["fat_id"] is not None:
        match(part["fat_id"], _FAT_ID, f"{label}.fat_id")
    start = number(part["start_sectors"], 0, parent["sectors"] - 1, f"{label}.start_sectors")
    number(part["sectors"], 1, parent["sectors"] - start, f"{label}.sectors")


def _check_parent(parent, label):
    common = ("kind", "device", "sectors", "partitions")
    kind = parent.get("kind") if isinstance(parent, dict) else None
    if kind == "sd":
        fields(parent, (*common, "cid"), label)
        match(parent["device"], r"/dev/mmcblk(?:0|[1-9][0-9]*)", f"{label}.device")
        if match(parent["cid"], r"[0-9a-f]{32}", f"{label}.cid") == "0" * 32:
            raise ValueError(f"{label}: empty SD CID")
    elif kind == "usb":
        fields(parent, (*common, "serial", "usb_id"), label)
        match(parent["device"], r"/dev/sd[a-z]+", f"{label}.device")
        match(parent["serial"], r"[A-Za-z0-9._-]{1,80}", f"{label}.serial")
        match(parent["usb_id"], USB_ID, f"{label}.usb_id")
    else:
        raise ValueError(f"{label}: expected sd or usb")
    number(parent["sectors"], 1, _MAX_SECTORS, f"{label}.sectors")
    for index, part in enumerate(_array(parent["partitions"], f"{label}.partitions")):
        _check_partition(part, parent, f"{label}.partitions[{index}]")


def select_registered_partition(parents, media):
    """Resolve a partition from observed parents and an expected validated medium."""
    parent_paths, part_paths, devnums = set(), set(), set()
    matches, fat_matches = [], []
    # Count weaker identity matches first: another copy of the serial/CID
    # still makes the evidence ambiguous even if its size or USB ID differs.
    identity = "cid" if media["kind"] == "sd" else "serial"
    for index, parent in enumerate(_array(parents, "observation.parents")):
        _check_parent(parent, f"observation.parents[{index}]")
        if parent["device"] in parent_paths:
            raise ValueError("observation: duplicate physical device")
        parent_paths.add(parent["device"])
        if parent["kind"] == media["kind"] and parent[identity] == media[identity]:
            matches.append(parent)
        for part in parent["partitions"]:
            if part["device"] in part_paths or part["devnum"] in devnums:
                raise ValueError("observation: duplicate partition device or devnum")
            part_paths.add(part["device"])
            devnums.add(part["devnum"])
            if part["fat_id"] == media["fat_id"]:
                fat_matches.append((parent, part))

    if len(matches) != 1:
        raise ValueError("observation: expected exactly one registered physical medium")
    parent = matches[0]
    if parent["sectors"] != media["sectors"]:
        raise ValueError("observation: physical capacity differs from the inventory")
    if media["kind"] == "usb" and parent["usb_id"] != media["usb_id"]:
        raise ValueError("observation: USB media ID differs from the inventory")
    if len(fat_matches) != 1 or fat_matches[0][0] is not parent:
        raise ValueError("observation: expected one registered FAT ID on the registered medium")
    part = fat_matches[0][1]
    if (part["index"] != media["partition"] or part["fstype"] != "vfat"
            or part["start_sectors"] != _BOOT_START or part["sectors"] != _BOOT_SECTORS):
        raise ValueError("observation: registered FAT partition has wrong index, type, or geometry")
    for other in parent["partitions"]:
        start = other["start_sectors"]
        if (other is not part and start < _BOOT_START + _BOOT_SECTORS
                and start + other["sectors"] > _BOOT_START):
            raise ValueError("observation: registered FAT partition overlaps another partition")
    return {"device": part["device"], "devnum": part["devnum"]}


def check_observation(fleet, handoff, observed):
    """Resolve one partition from a schema-1 report using an already validated fleet.

    All parent rows carry the physical device name; all child rows must name
    actual partitions of that device. Sizes and offsets are in 512-byte sectors.
    """
    fields(handoff, _HANDOFF, "handoff")
    for key, pattern in _HANDOFF.items():
        match(handoff[key], pattern, f"handoff.{key}")
    unit = get_unit(fleet, handoff["unit"])
    if handoff["aml_dt"] != unit["aml_dt"]:
        raise ValueError("handoff: aml_dt differs from the inventory")

    fields(observed, _OBSERVATION, "observation")
    number(observed["schema"], 1, 1, "observation.schema")
    if observed["root_fs"] != "rootfs" or _array(observed["swap_devices"], "observation.swap_devices"):
        raise ValueError("observation: expected rootfs and no swap")
    board = fleet["boards"][unit["board"]]
    for key, expected in (("soc", board["soc"]), ("model", board["dt_model"]),
                          ("mac", unit["mac"]), ("phy_id", board["phy_id"])):
        if observed[key] != expected:
            raise ValueError(f"observation: {key} differs from the inventory")

    known = {row["usb_id"] for row in fleet["tuners"].values()}
    expected_tuner = fleet["tuners"][unit["tuner"]]["usb_id"]
    seen = [match(value, USB_ID, "observation tuner USB ID")
            for value in _array(observed["tuners"], "observation.tuners")]
    if [value for value in seen if value in known] != [expected_tuner]:
        raise ValueError("observation: expected exactly one registered tuner, matching the unit")
    return select_registered_partition(observed["parents"], unit["media"])

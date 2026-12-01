"""Check an offline spare-medium report; never authorize use of the device."""
from x96_boot_observation import select_registered_partition
from x96_fleet import fields, get_unit, match, number, validate_fleet, validate_media
from x96_media_geometry import FAT_SECTORS, PARTITION_START


_REPORT = ("schema", "parents", "disk_sequences", "root_devnum", "mounts", "swap", "holders")
_DEVNUM = r"(?:0|[1-9][0-9]{0,3}):(?:0|[1-9][0-9]{0,6})"


def _devnum(value, label, *, physical=False):
    value = match(value, _DEVNUM, label)
    major, minor = map(int, value.split(":"))
    number(major, int(physical), 2**12 - 1, label)
    number(minor, 0, 2**20 - 1, label)
    return value


def _devnums(values, label):
    if not isinstance(values, list):
        raise ValueError(f"{label}: expected array")
    devnums = {_devnum(value, label) for value in values}
    if len(devnums) != len(values):
        raise ValueError(f"{label}: duplicate devnum")
    return devnums


def _select_stage_partition(observed, spare):
    parents = observed["parents"]
    if not isinstance(parents, list):
        raise ValueError("stage.parents: expected array")
    # Keep physical identity, FAT ID and fixed geometry in the boot selector.
    # Its schema predates the whole-device devnum required at this boundary.
    boot_parents = []
    for parent in parents:
        if not isinstance(parent, dict) or "devnum" not in parent:
            raise ValueError("stage.parents: missing whole-device devnum")
        boot_parents.append({key: value for key, value in parent.items() if key != "devnum"})
    return select_registered_partition(boot_parents, spare)


def _target_family(observed, selected):
    sequences = observed["disk_sequences"]
    if not isinstance(sequences, dict):
        raise ValueError("stage.disk_sequences: expected path-to-sequence object")
    devnums, paths, parent_sequences = set(), set(), set()
    target = None
    for parent in observed["parents"]:
        device_sequence = number(sequences.get(parent["device"]), 1, 2**64 - 1,
                                 "stage whole-device disk sequence")
        if device_sequence in parent_sequences:
            raise ValueError("stage: disk sequence reused by distinct whole devices")
        parent_sequences.add(device_sequence)
        family = set()
        for row in (parent, *parent["partitions"]):
            path = row["device"]
            devnum = _devnum(row["devnum"], "stage device devnum", physical=True)
            if devnum in devnums or path in paths:
                raise ValueError("stage: duplicate device path or reused devnum")
            devnums.add(devnum)
            paths.add(path)
            family.add(devnum)
            number(sequences.get(path), device_sequence, device_sequence, "stage disk sequence")
        if any(part["device"] == selected["device"] and part["devnum"] == selected["devnum"]
               for part in parent["partitions"]):
            target = parent, family, device_sequence
    if sequences.keys() != paths:
        raise ValueError("stage: disk sequence paths differ from reported topology")
    if target is None:
        raise ValueError("stage: selected partition missing from topology")
    return target


def check_registered_spare(fleet, unit_id, registered_spare):
    """Validate the separately registered medium and return the excluded FAT IDs."""
    unit = get_unit(validate_fleet(fleet), unit_id)
    spare_id = validate_media(registered_spare, "registered spare")
    if registered_spare["sectors"] < PARTITION_START + FAT_SECTORS:
        raise ValueError("stage: spare is smaller than the fixed FAT image geometry")
    if spare_id[0] != unit["media"]["kind"]:
        raise ValueError("stage: spare transport differs from the unit")
    live_fat_ids = set()
    for row in fleet["units"].values():
        media = row["media"]
        if spare_id == validate_media(media, "fleet medium"):
            raise ValueError("stage: spare uses a registered fleet physical identity")
        live_fat_ids.add(media["fat_id"])
    if registered_spare["fat_id"] in live_fat_ids:
        raise ValueError("stage: spare uses a registered fleet FAT ID")
    return frozenset(live_fat_ids)


def check_stage_medium(fleet, unit_id, registered_spare, observed):
    """Return a redacted FAT partition match or raise ValueError.

    Supply a complete fleet and an independently registered spare in the fleet
    media format, not derived from the observation. Schema 1 uses existing boot
    parent/partition rows with an added whole-device devnum on each parent.
    ``disk_sequences`` covers every reported whole and partition path. Mounts,
    swap and holders report distinct source devnums (a holder entry identifies
    a device with at least one holder, not the holder). Mounts include the root.
    The caller must supply an unchanged, coherent snapshot of the whole device,
    all its descendants and relevant users, including indirect users. A single
    mount namespace, for example, need not expose all users of a device.

    This only checks caller-supplied data. It does not establish provenance,
    completeness, freshness, exclusivity, or an operator approval. An absent
    usage flag is not a device lease or permission to write. There is no live
    producer, device open, mount or write path in this module.
    """
    live_fat_ids = check_registered_spare(fleet, unit_id, registered_spare)

    fields(observed, _REPORT, "stage report")
    number(observed["schema"], 1, 1, "stage.schema")
    selected = _select_stage_partition(observed, registered_spare)
    target, target_devnums, disk_sequence = _target_family(observed, selected)
    if any(part["fat_id"] in live_fat_ids for part in target["partitions"]):
        raise ValueError("stage: a partition of the spare uses a registered fleet FAT ID")

    root = _devnum(observed["root_devnum"], "stage.root_devnum")
    mounts = _devnums(observed["mounts"], "stage.mounts")
    swap = _devnums(observed["swap"], "stage.swap")
    holders = _devnums(observed["holders"], "stage.holders")
    if root not in mounts:
        raise ValueError("stage: root devnum missing from mounts")
    if target_devnums & ({root} | mounts | swap | holders):
        raise ValueError("stage: spare or a descendant is root, mounted, swap or has holders")
    return {"unit": unit_id, **selected, "disk_sequence": disk_sequence, "write_authorized": False}

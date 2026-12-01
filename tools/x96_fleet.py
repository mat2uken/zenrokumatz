"""Validated board, media and recording inventory for X96Max host tools."""
import ipaddress
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "board/x96max/fleet.json"
SLUG = r"[a-z0-9][a-z0-9-]*"
USB_ID = r"[0-9a-f]{4}:[0-9a-f]{4}"
UNIT = r"unit[1-9][0-9]*"


def load_json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique)


def fields(value, required, label, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        raise ValueError(f"{label}: wrong fields")
    return value


def match(value, pattern, label):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"{label}: invalid value")
    return value


def number(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label}: expected integer in {low}..{high}")
    return value


def boolean(value, label):
    if type(value) is not bool:
        raise ValueError(f"{label}: expected boolean")


def ipv4(value, label):
    try:
        if not isinstance(value, str) or str(ipaddress.IPv4Address(value)) != value:
            raise ValueError
    except ValueError as exc:
        raise ValueError(f"{label}: invalid IPv4 address") from exc
    return value


def rows(value, pattern, label):
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{label}: empty or invalid table")
    for key, row in value.items():
        yield match(key, pattern, label), row


def validate_media(media, label):
    kind = media.get("kind") if isinstance(media, dict) else None
    common = ("kind", "sectors", "partition", "fat_id")
    if kind == "sd":
        fields(media, (*common, "cid"), label)
        identity = match(media["cid"], r"[0-9a-f]{32}", f"{label}.cid")
        if identity == "0" * 32:
            raise ValueError(f"{label}: empty SD CID")
    elif kind == "usb":
        fields(media, (*common, "serial", "usb_id"), label)
        match(media["usb_id"], USB_ID, f"{label}.usb_id")
        identity = match(media["serial"], r"[A-Za-z0-9._-]{6,80}", f"{label}.serial")
    else:
        raise ValueError(f"{label}: expected sd or usb")
    number(media["sectors"], 1, 2**63 - 1, f"{label}.sectors")
    number(media["partition"], 1, 4, f"{label}.partition")
    match(media["fat_id"], r"[0-9A-F]{4}-[0-9A-F]{4}", f"{label}.fat_id")
    return kind, identity


def validate_fleet(data):
    fields(data, ("schema", "boards", "tuners", "services", "nas", "units"), "fleet")
    number(data["schema"], 1, 1, "fleet.schema")
    for key, row in rows(data["boards"], SLUG, "boards"):
        fields(row, ("soc", "ram_mib", "phy_id", "phy_mode", "dtb", "dt_model",
                     "vdec", "memory", "uboot"), key)
        match(row["soc"], r"[A-Z0-9]+", f"{key}.soc")
        number(row["ram_mib"], 1, 65536, f"{key}.ram_mib")
        match(row["phy_id"], r"[0-9a-f]{8}", f"{key}.phy_id")
        match(row["phy_mode"], r"rmii|rgmii(?:-id|-rxid|-txid)?", f"{key}.phy_mode")
        match(row["dtb"], SLUG + r"\.dtb", f"{key}.dtb")
        match(row["dt_model"], r"[^\x00-\x1f\x7f]{1,128}", f"{key}.dt_model")
        match(row["vdec"], r"amlogic,[a-z0-9-]+", f"{key}.vdec")
        memory = row["memory"]
        if not isinstance(memory, list) or len(memory) != 2:
            raise ValueError(f"{key}.memory: expected base and size")
        limit = row["ram_mib"] << 20
        number(memory[0], 0, limit - 1, f"{key}.memory.base")
        number(memory[1], 1, limit - memory[0], f"{key}.memory.size")
        boot = fields(row["uboot"], ("transport", "usb_init", "usb_init_tftp"), f"{key}.uboot")
        match(boot["transport"], r"mmc|usb", f"{key}.uboot.transport")
        boolean(boot["usb_init"], f"{key}.uboot.usb_init")
        boolean(boot["usb_init_tftp"], f"{key}.uboot.usb_init_tftp")
        if boot["transport"] == "usb" and not boot["usb_init"]:
            raise ValueError(f"{key}: USB boot requires USB initialization")

    for key, row in rows(data["tuners"], SLUG, "tuners"):
        fields(row, ("usb_id", "cfw", "card"), key)
        match(row["usb_id"], USB_ID, f"{key}.usb_id")
        boolean(row["cfw"], f"{key}.cfw")
        match(row["card"], r"local|remote", f"{key}.card")

    for key, row in rows(data["services"], SLUG, "services"):
        fields(row, ("name", "system", "channel", "sid", "network_id", "features"), key, ("tsid",))
        match(row["name"], r"[^\x00-\x1f\x7f]{1,128}", f"{key}.name")
        system = match(row["system"], r"terrestrial|bs|cs", f"{key}.system")
        pattern = r"[1-9][0-9]*" if system == "terrestrial" else rf"{system.upper()}[0-9]{{2}}_[0-9]"
        match(row["channel"], pattern, f"{key}.channel")
        number(row["sid"], 1, 65535, f"{key}.sid")
        number(row["network_id"], 1, 65535, f"{key}.network_id")
        boolean(row["features"], f"{key}.features")
        if system != "terrestrial" or "tsid" in row:
            number(row.get("tsid"), 1, 65535, f"{key}.tsid")

    nas = fields(data["nas"], ("ipv4", "manager_port"), "nas")
    ipv4(nas["ipv4"], "nas.ipv4")
    number(nas["manager_port"], 1, 65535, "nas.manager_port")
    seen = {"ipv4": {nas["ipv4"]}, "mac": set(), "host_key": set(), "media": set(), "hostname": set()}
    for key, row in rows(data["units"], UNIT, "units"):
        fields(row, ("board", "aml_dt", "mac", "host_key", "media", "tuner",
                     "hostname", "ipv4", "service", "port", "legacy_root"), key)
        match(row["legacy_root"], r"ram|ext4", f"{key}.legacy_root")
        for attr, table in (("board", "boards"), ("tuner", "tuners"), ("service", "services")):
            ref = match(row[attr], SLUG, f"{key}.{attr}")
            if ref not in data[table]:
                raise ValueError(f"{key}.{attr}: unknown {ref}")
        match(row["aml_dt"], r"[A-Za-z0-9_]{1,80}", f"{key}.aml_dt")
        match(row["mac"], r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", f"{key}.mac")
        if row["mac"] == "00:00:00:00:00:00" or int(row["mac"][:2], 16) & 1:
            raise ValueError(f"{key}.mac: not a unicast chassis address")
        match(row["host_key"], r"SHA256:[A-Za-z0-9+/]{43}", f"{key}.host_key")
        match(row["hostname"], SLUG, f"{key}.hostname")
        ipv4(row["ipv4"], f"{key}.ipv4")
        number(row["port"], 1, 65535, f"{key}.port")
        media_id = validate_media(row["media"], f"{key}.media")
        board = data["boards"][row["board"]]
        if (media_id[0] == "sd") != (board["uboot"]["transport"] == "mmc"):
            raise ValueError(f"{key}: board transport and registered media differ")
        for attr, values in seen.items():
            value = media_id if attr == "media" else row[attr]
            if value in values:
                raise ValueError(f"{key}.{attr}: duplicates another inventory entry")
            values.add(value)
    return data


def load_fleet(path=FLEET):
    return validate_fleet(load_json(path))


def get_unit(fleet, name):
    match(name, UNIT, "unit")
    if name not in fleet["units"]:
        raise ValueError(f"unregistered unit: {name}")
    return fleet["units"][name]

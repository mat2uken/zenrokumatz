"""Collect board and RAM-boot evidence from caller-supplied Linux filesystem trees.

The report is not an attestation or permission to mount a device. The
observation gate compares it to the fleet inventory and verifies media.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat

from x96_mount_evidence import MAX_MOUNTINFO, parse_mountinfo


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_ATTRIBUTE_LIMIT = 4096
_USB_ENTRY_LIMIT = 4096
_MDIO_ENTRY_LIMIT = 4096
_DT_ENTRY_LIMIT = 32768
_DEVICES = Path("devices")
_DT = Path("firmware/devicetree/base")
_MDIO = Path("bus/mdio_bus")
_MDIO_CLASS = Path("class/mdio_bus")
_MUX_SELECT = {"rgmii": 0, "rmii": 1}
_HEX4 = r"[0-9a-fA-F]{4}"
# meson-gx-socinfo decodes the chip major and package independently of the
# DT model. Accept only the kernel spellings for the supported majors.
_SOC = {
    "G12A (S905D2)": "G12A", "G12A (S905Y2)": "G12A", "G12A (S905X2)": "G12A",
    "SM1 (S905D3)": "SM1", "SM1 (S905X3)": "SM1",
}


class _Tree:
    """Resolve saved symlinks, then open canonical paths from a pinned root."""

    def __init__(self, root: Path, fd: int, label: str):
        self.root = root
        self.fd = fd
        self.label = label

    @classmethod
    @contextmanager
    def open(cls, path: Path, label: str):
        try:
            root = path.resolve(strict=True)
            fd = os.open(root, _DIR_FLAGS)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"{label}: cannot open observation root") from exc
        try:
            yield cls(root, fd, label)
        finally:
            os.close(fd)

    def resolve(self, path: Path, below: Path = Path(".")) -> Path:
        try:
            resolved = (self.root / path).resolve(strict=True).relative_to(self.root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(f"{self.label}/{path}: missing, invalid or escaping path") from exc
        if resolved == below or not resolved.is_relative_to(below):
            raise ValueError(f"{self.label}/{path}: resolved path must be below {below}")
        return resolved

    @contextmanager
    def directory(self, resolved: Path):
        # Do not follow any newly substituted symlink in the canonical path.
        fd = os.dup(self.fd)
        try:
            for part in resolved.parts:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        except OSError as exc:
            raise ValueError(f"{self.label}/{resolved}: cannot read observation path") from exc
        finally:
            os.close(fd)

    def entry_mode(self, path: Path):
        with self.directory(path.parent) as parent:
            try:
                return os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode
            except FileNotFoundError:
                return None

    def link(self, path: Path, below: Path, *, optional=False):
        mode = self.entry_mode(path)
        if mode is None and optional:
            return None
        if mode is None or not stat.S_ISLNK(mode):
            raise ValueError(f"{self.label}/{path}: expected a sysfs link")
        target = self.resolve(path, below)
        with self.directory(target):
            return target

    def read(self, path: Path, *, below: Path = Path("."), limit: int = _ATTRIBUTE_LIMIT,
             direct=False) -> bytes:
        resolved = self.resolve(path, below)
        if direct and resolved != path:
            raise ValueError(f"{self.label}/{path}: expected a direct attribute")
        with self.directory(resolved.parent) as parent:
            label = f"{self.label}/{path}"
            if not stat.S_ISREG(os.stat(resolved.name, dir_fd=parent, follow_symlinks=False).st_mode):
                raise ValueError(f"{label}: expected a regular observation file")
            fd = os.open(resolved.name, _READ_FLAGS, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError(f"{label}: expected a regular observation file")
                data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError(f"{label}: oversized observation file")
            return data


def _ascii(data, label):
    try:
        return data.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label}: expected ASCII evidence") from exc


def _attribute(sys, device, name, pattern, *, direct=False):
    value = _ascii(sys.read(device / name, below=device, direct=direct), name)
    if not re.fullmatch(pattern + r"\n", value):
        raise ValueError(f"{name}: malformed sysfs attribute")
    return value[:-1]


def _root_fs(proc):
    text = _ascii(proc.read(Path("self/mountinfo"), limit=MAX_MOUNTINFO), "mountinfo")
    if not text.endswith("\n"):
        raise ValueError("mountinfo: incomplete report")
    roots = [row for row in parse_mountinfo(text) if row.target == "/"]
    if len(roots) != 1:
        raise ValueError("mountinfo: expected exactly one root mount")
    row = roots[0]
    major, minor = map(int, row.devnum.split(":"))
    # Linux 6.18.62 mounts the initial rootfs with type and source "rootfs";
    # the TMPFS implementation option changes neither field in mountinfo.
    if (row.root != "/" or row.fstype != "rootfs" or row.source != "rootfs"
            or row.mount_id != row.parent_id or major != 0 or not 0 < minor < 2**20):
        raise ValueError("mountinfo: expected the initial RAM rootfs")
    return row.fstype


def _no_swap(proc):
    text = _ascii(proc.read(Path("swaps")), "swaps")
    header, sep, remainder = text.partition("\n")
    if not sep or not re.fullmatch(r"Filename[ \t]+Type[ \t]+Size[ \t]+Used[ \t]+Priority", header):
        raise ValueError("swaps: malformed header")
    if remainder:
        raise ValueError("swaps: expected no active swap (header only)")
    return []


def _dt_u32(sys, node, name):
    data = sys.read(node / name, below=node, limit=4, direct=True)
    if len(data) != 4:
        raise ValueError(f"{node}/{name}: expected one 32-bit big-endian DT cell")
    return int.from_bytes(data, "big")


def _dt_phandle(sys, node, name):
    value = _dt_u32(sys, node, name)
    if value in (0, 0xffffffff):
        raise ValueError(f"{node}/{name}: reserved DT phandle")
    return value


def _dt_phandles(sys):
    # A phandle identifies one node in the whole running DT, not only in the
    # subtree that happens to have an enumerated MDIO device. Do not follow
    # directory symlinks in the DT or permit a property to alias another node.
    found, pending = {}, [_DT]
    count = 0
    while pending:
        node = pending.pop()
        props = set()
        with sys.directory(node) as fd, os.scandir(fd) as entries:
            for entry in entries:
                count += 1
                if count > _DT_ENTRY_LIMIT:
                    raise ValueError("DT: too many entries")
                if entry.name in ("phandle", "linux,phandle"):
                    props.add(entry.name)
                elif entry.is_dir(follow_symlinks=False):
                    pending.append(node / entry.name)
        values = {_dt_phandle(sys, node, name) for name in props}
        if len(values) > 1:
            raise ValueError(f"{node}: conflicting phandle properties")
        for handle in values:
            if handle in found:
                raise ValueError(f"DT: duplicate phandle {handle:#x}")
            found[handle] = node
    return found


def _dt_strings(sys, node, name):
    data = _ascii(sys.read(node / name, below=node, direct=True), name)
    if not re.fullmatch(r"(?:[ -~]+\x00)+", data):
        raise ValueError(f"{node}/{name}: expected NUL-terminated DT strings")
    return data[:-1].split("\x00")


def _mdio_member(sys, node, parent, of_node):
    # Linux puts the mii_bus class device under its physical parent. The
    # child mux bus is under the mux platform device, not under the MAC.
    if (node.parent != parent / "mdio_bus"
            or sys.link(_MDIO_CLASS / node.name, _DEVICES) != node
            or sys.link(node / "of_node", _DT) != of_node):
        raise ValueError("MDIO: bus does not match its physical parent and DT node")


def _mdio_phy(sys, hardware, eth_node):
    handles = _dt_phandles(sys)
    phy_node = handles.get(_dt_phandle(sys, eth_node, "phy-handle"))
    if phy_node is None:
        raise ValueError("phy-handle: no matching live DT node")
    branch, mux = phy_node.parent, phy_node.parent.parent
    mdio_node = eth_node / "mdio"
    mode = _dt_strings(sys, eth_node, "phy-mode")
    if len(mode) != 1 or _MUX_SELECT.get(mode[0]) != _dt_u32(sys, branch, "reg"):
        raise ValueError("phy-mode: does not match the Meson MDIO mux branch")
    if (not mux.is_relative_to(_DT) or mux == _DT
            or "amlogic,g12a-mdio-mux" not in _dt_strings(sys, mux, "compatible")
            or "snps,dwmac-mdio" not in _dt_strings(sys, mdio_node, "compatible")):
        raise ValueError("MDIO: unexpected DT controller or multiplexer")
    parent_node = handles.get(_dt_phandle(sys, mux, "mdio-parent-bus"))
    if parent_node != mdio_node:
        raise ValueError("MDIO: mux DT parent is not the Ethernet controller bus")
    for node in (eth_node, mdio_node, mux, branch, phy_node):
        if (sys.entry_mode(node / "status") is not None
                and _dt_strings(sys, node, "status") not in (["okay"], ["ok"])):
            raise ValueError(f"{node}: disabled DT node")
    # For a Clause 22 PHY with a declared ID, phylib can register the ID
    # from compatible without reading the hardware (fwnode_mdio.c). In that
    # case even a valid sysfs phy_id is not independent evidence.
    if (sys.entry_mode(phy_node / "compatible") is not None
            and any(value.startswith("ethernet-phy-id")
                    for value in _dt_strings(sys, phy_node, "compatible"))):
        raise ValueError("MDIO: DT-declared PHY ID is not an independent observation")

    with sys.directory(hardware / "mdio_bus") as fd, os.scandir(fd) as entries:
        first = next(entries, None)
        if first is None or next(entries, None) is not None or not first.is_dir(follow_symlinks=False):
            raise ValueError("MDIO: expected one Ethernet controller bus")
    _mdio_member(sys, hardware / "mdio_bus" / first.name, hardware, mdio_node)

    registered = _MDIO / "devices"
    matches, seen = [], set()
    with sys.directory(registered) as fd, os.scandir(fd) as entries:
        for index, entry in enumerate(entries):
            if index >= _MDIO_ENTRY_LIMIT:
                raise ValueError("MDIO: too many registered devices")
            dev = sys.link(registered / entry.name, _DEVICES)
            if dev in seen or dev.name != entry.name:
                raise ValueError("MDIO: duplicate or mislabeled device route")
            seen.add(dev)
            if sys.link(dev / "subsystem", Path("bus")) != _MDIO:
                raise ValueError("MDIO: mismatched device subsystem")
            if sys.link(dev / "of_node", _DT, optional=True) == phy_node:
                matches.append(dev)
    if len(matches) != 1:
        raise ValueError("MDIO: expected one registered PHY for Ethernet phy-handle")
    phy = matches[0]
    bus = phy.parent
    mux_device = bus.parent.parent
    if (not mux_device.is_relative_to(_DEVICES) or mux_device == _DEVICES
            or sys.link(mux_device / "of_node", _DT) != mux):
        raise ValueError("MDIO: PHY is not under the matching physical multiplexer")
    _mdio_member(sys, bus, mux_device, branch)
    addr = _dt_u32(sys, phy_node, "reg")
    if not 0 <= addr < 32 or phy.name != f"{bus.name}:{addr:02x}":
        raise ValueError("MDIO: PHY address does not match DT reg")
    return phy


def _net(sys, ethernet):
    net = sys.link(Path("class/net") / ethernet, _DEVICES)
    hardware = sys.link(net / "device", _DEVICES)
    if net.parent != hardware / "net" or net.name != ethernet:
        raise ValueError("Ethernet: net device is not under its hardware parent")
    eth_node = sys.link(hardware / "of_node", _DT)
    if "amlogic,meson-g12a-dwmac" not in _dt_strings(sys, eth_node, "compatible"):
        raise ValueError("Ethernet: unsupported hardware DT node")
    phy = _mdio_phy(sys, hardware, eth_node)
    # The optional phylib links are corroboration, never an alternate authority.
    attached_phy = sys.link(net / "phydev", _DEVICES, optional=True)
    if attached_phy is not None and attached_phy != phy:
        raise ValueError("phydev: does not match the selected MDIO device")
    attached_net = sys.link(phy / "attached_dev", _DEVICES, optional=True)
    if attached_net is not None and attached_net != net:
        raise ValueError("attached_dev: does not match the network device")
    mac = _attribute(sys, net, "address", r"[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}")
    phy_id = _attribute(sys, phy, "phy_id", r"0x[0-9a-fA-F]{8}", direct=True)[2:]
    return mac.lower(), phy_id.lower()


def _usb_devtype(sys, device):
    text = _ascii(sys.read(device / "uevent", below=device), "USB uevent")
    if not text.endswith("\n"):
        raise ValueError("USB uevent: incomplete report")
    properties = {}
    for line in text[:-1].split("\n"):
        key, sep, value = line.partition("=")
        if (not sep or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key) or key in properties
                or not re.fullmatch(r"[ -~]*", value)):
            raise ValueError("USB uevent: malformed or duplicate property")
        properties[key] = value
    devtype = properties.get("DEVTYPE")
    if devtype not in ("usb_device", "usb_interface"):
        raise ValueError("USB uevent: expected usb_device or usb_interface DEVTYPE")
    return devtype


def _usb_ids(sys):
    bus = sys.resolve(Path("bus/usb/devices"))
    names = []
    with sys.directory(bus) as fd, os.scandir(fd) as entries:
        for entry in entries:
            if len(names) >= _USB_ENTRY_LIMIT:
                raise ValueError("USB: too many device entries")
            names.append(entry.name)
    seen, ids = set(), []
    for name in sorted(names):
        device = sys.resolve(bus / name, Path("devices"))
        if device in seen:
            raise ValueError("USB: duplicate route to the same device")
        seen.add(device)
        if _usb_devtype(sys, device) == "usb_device":
            vendor = _attribute(sys, device, "idVendor", _HEX4)
            product = _attribute(sys, device, "idProduct", _HEX4)
            ids.append(f"{vendor}:{product}".lower())
    # Keep duplicate IDs from distinct devices so the gate can detect a second tuner.
    return ids


def collect_board(sys_root: Path, proc_root: Path, *, ethernet="eth0") -> dict:
    """Return the schema-1 report fields except media parents, or raise ValueError."""
    if not isinstance(ethernet, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", ethernet):
        raise ValueError("ethernet: invalid interface name")
    with _Tree.open(sys_root, "sys") as sys, _Tree.open(proc_root, "proc") as proc:
        root_fs = _root_fs(proc)
        swap_devices = _no_swap(proc)
        soc_device = sys.resolve(_DEVICES / "soc0", _DEVICES)
        soc_id = _attribute(sys, soc_device, "soc_id", r"[ -~]+")
        if soc_id not in _SOC:
            raise ValueError("soc_id: unsupported Meson chip identification")
        model = _ascii(sys.read(_DT / "model", limit=129), "model")
        if not re.fullmatch(r"[ -~]{1,128}\x00", model):
            raise ValueError("model: expected one NUL-terminated FDT string")
        mac, phy_id = _net(sys, ethernet)
        return dict(schema=1, root_fs=root_fs, swap_devices=swap_devices, soc=_SOC[soc_id],
                    model=model[:-1], mac=mac, phy_id=phy_id, tuners=_usb_ids(sys))

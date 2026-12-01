"""Collect schema-1 SD/USB parent rows from a caller-selected Linux sysfs tree.

The tree must be kernel sysfs or a trusted saved fixture. The collector does
not open /dev paths, run programs, or mount anything. Only partitions of SD
cards and USB SCSI disks are probed; duplicate FAT IDs on eMMC, non-USB disks,
whole-disk filesystems, or unsupported device families are not ruled out.
"""
from collections import deque
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Callable

from x96_fleet import match


_WHOLE = re.compile(r"mmcblk[0-9]+|sd[a-z]+")
_CHILD = re.compile(r"(mmcblk[0-9]+)p([0-9]+)|(sd[a-z]+)([0-9]+)")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_SECTORS = 2**63 - 1
_MAX_INDEX = 2**20 - 1
_USB_SUBSYSTEM = ("bus", "usb")
_MAX_ATTRIBUTE = 4096


@dataclass(frozen=True)
class _Node:
    path: tuple[str, ...]
    inode: tuple[int, int]


@dataclass(frozen=True)
class _Disk:
    node: _Node
    devnum: str
    sectors: int
    backing: _Node | None
    medium: dict | None
    diskseq: int | None


@dataclass(frozen=True)
class _Part:
    node: _Node
    devnum: str
    index: int
    start: int
    size: int


def _inode(st):
    return st.st_dev, st.st_ino


class _Tree:
    def __init__(self, root, fd):
        self.root = root
        self.fd = fd

    @contextmanager
    def directory(self, path, *, follow=False):
        """Resolve directory symlinks without looking up even an intermediate outside root."""
        names = []
        fds = [self.fd]
        pending = deque(path)
        links = 0
        with ExitStack() as stack:
            while pending:
                name = pending.popleft()
                if name == "..":
                    if not names:
                        raise ValueError("sysfs: symlink escapes the supplied root")
                    names.pop()
                    fds.pop()
                    continue
                if follow and stat.S_ISLNK(os.stat(name, dir_fd=fds[-1],
                                                   follow_symlinks=False).st_mode):
                    links += 1
                    if links > 40:
                        raise ValueError("sysfs: too many symlink hops")
                    target = PurePosixPath(os.readlink(name, dir_fd=fds[-1]))
                    if target.is_absolute():
                        try:
                            target = target.relative_to(self.root)
                        except ValueError as exc:
                            raise ValueError("sysfs: symlink escapes the supplied root") from exc
                        names.clear()
                        del fds[1:]
                    pending.extendleft(reversed(target.parts))
                    continue
                fd = os.open(name, _DIR_FLAGS, dir_fd=fds[-1])
                stack.callback(os.close, fd)
                fds.append(fd)
                names.append(name)
            yield fds[-1], _Node(tuple(names), _inode(os.fstat(fds[-1])))

    def link(self, path, *, optional=False):
        with self.directory(path[:-1]) as (fd, _):
            try:
                mode = os.stat(path[-1], dir_fd=fd, follow_symlinks=False).st_mode
            except FileNotFoundError:
                if optional:
                    return None
                raise
            if not stat.S_ISLNK(mode):
                raise ValueError(f"sysfs: expected symlink at {'/'.join(path)}")
        with self.directory(path, follow=True) as (_, node):
            return node

    def children(self, path):
        with self.directory(path) as (fd, _):
            return sorted(os.listdir(fd))

    def attribute(self, node, name, *, optional=False):
        label = f"sysfs: {'/'.join((*node.path, name))}"
        with self.directory(node.path) as (fd, current):
            if current != node:
                raise ValueError(f"{label}: directory changed during collection")
            try:
                before = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if optional:
                    return None
                raise
            if not stat.S_ISREG(before.st_mode):
                raise ValueError(f"{label}: expected a regular sysfs attribute")
            attr = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(attr, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not stat.S_ISREG(opened.st_mode) or _inode(opened) != _inode(before):
                    raise ValueError(f"{label}: attribute changed during collection")
                data = stream.read(_MAX_ATTRIBUTE + 1)
        if len(data) > _MAX_ATTRIBUTE:
            raise ValueError(f"{label}: attribute too large")
        return data.decode("ascii").removesuffix("\n")


def _decimal(text, low, high, label):
    match(text, rf"0|[1-9][0-9]{{0,{len(str(high)) - 1}}}", label)
    value = int(text)
    if not low <= value <= high:
        raise ValueError(f"{label}: out of range")
    return value


def _devnum(text):
    match(text, r"[0-9]{1,4}:[0-9]{1,7}", "sysfs devnum")
    major, minor = text.split(":")
    _decimal(major, 1, 2**12 - 1, "sysfs major")
    _decimal(minor, 0, _MAX_INDEX, "sysfs minor")
    return text


def _validate_block(tree, name):
    node = tree.link(("class", "block", name))
    if (len(node.path) < 4 or node.path[0] != "devices" or node.path[1] == "virtual"
            or node.path[-1] != name):
        raise ValueError(f"sysfs: {name} does not resolve to its physical /devices entry")
    devnum = _devnum(tree.attribute(node, "dev"))
    if tree.link(("dev", "block", devnum)) != node:
        raise ValueError(f"sysfs: {name} devnum alias differs from its class entry")
    return node, devnum


def _usb_type(tree, ancestor):
    subsystem = tree.link((*ancestor.path, "subsystem"), optional=True)
    uevent = tree.attribute(ancestor, "uevent", optional=True)
    types = [] if uevent is None else [line[8:] for line in uevent.split("\n")
                                      if line.startswith("DEVTYPE=")]
    is_usb = subsystem is not None and subsystem.path == _USB_SUBSYSTEM
    if (len(types) > 1 or (is_usb and types not in (["usb_device"], ["usb_interface"]))
            or (subsystem is not None and not is_usb
                and any(value.startswith("usb_") for value in types))):
        raise ValueError("sysfs: ambiguous USB ancestor DEVTYPE")
    return types[0] if types else None


def _usb_medium(tree, path):
    interface = None
    for depth in range(len(path), 1, -1):
        with tree.directory(path[:depth]) as (_, ancestor):
            usb_type = _usb_type(tree, ancestor)
            if usb_type == "usb_interface":
                interface = ancestor.path
            elif usb_type == "usb_device":
                if interface is not None and interface[:-1] != ancestor.path:
                    raise ValueError("sysfs: USB interface lacks its direct usb_device parent")
                serial = match(tree.attribute(ancestor, "serial"), r"[A-Za-z0-9._-]{1,80}",
                               "sysfs USB serial")
                vendor, product = (match(tree.attribute(ancestor, name), r"[0-9A-Fa-f]{4}",
                                         f"sysfs USB {name}").lower()
                                   for name in ("idVendor", "idProduct"))
                return ancestor, dict(kind="usb", serial=serial, usb_id=f"{vendor}:{product}")
    if interface is not None:
        raise ValueError("sysfs: USB interface has no usb_device ancestor")
    return None, None


def _disk(tree, name, node, devnum):
    if node.path[-2] != "block" or tree.attribute(node, "partition", optional=True) is not None:
        raise ValueError(f"sysfs: {name} is not a whole physical disk")
    if name.startswith("mmcblk"):
        match(name, r"mmcblk(?:0|[1-9][0-9]*)", "sysfs MMC disk name")
        backing = tree.link((*node.path, "device"))
        if backing.path != node.path[:-2]:
            raise ValueError(f"sysfs: {name} device link does not name its MMC card ancestor")
        kind = match(tree.attribute(backing, "type"), r"SD|MMC", "sysfs MMC card type")
        medium = None
        if kind == "SD":
            cid = match(tree.attribute(backing, "cid"), r"[0-9a-f]{32}", "sysfs SD CID")
            if cid == "0" * 32:
                raise ValueError("sysfs: empty SD CID")
            medium = dict(kind="sd", cid=cid)
    else:
        backing, medium = _usb_medium(tree, node.path[:-2])
    sectors = _decimal(tree.attribute(node, "size"), int(medium is not None), _MAX_SECTORS,
                       f"sysfs {name} size")
    seq = None if medium is None else _decimal(tree.attribute(node, "diskseq"), 1, 2**64 - 1,
                                                f"sysfs {name} diskseq")
    return _Disk(node, devnum, sectors, backing, medium, seq)


def _child_name(name):
    child = _CHILD.fullmatch(name)
    if child is None:
        return None
    mmc, mmc_index, scsi, scsi_index = child.groups()
    index = _decimal(mmc_index or scsi_index, 1, _MAX_INDEX, "sysfs partition name/index")
    return mmc or scsi, index


def _partition(tree, name, node, devnum, disk, index):
    if node.path[:-1] != disk.node.path:
        raise ValueError(f"sysfs: {name} does not have its claimed direct disk parent")
    if _decimal(tree.attribute(node, "partition"), 1, _MAX_INDEX,
                f"sysfs {name} partition index") != index:
        raise ValueError(f"sysfs: {name} name/index mismatch")
    start = _decimal(tree.attribute(node, "start"), 0, disk.sectors - 1, f"sysfs {name} start")
    size = _decimal(tree.attribute(node, "size"), 1, disk.sectors - start, f"sysfs {name} size")
    return _Part(node, devnum, index, start, size)


def _snapshot(sys_root):
    try:
        root = Path(sys_root).resolve(strict=True)
        fd = os.open(root, _DIR_FLAGS)
        with ExitStack() as stack:
            stack.callback(os.close, fd)
            return _scan(_Tree(root, fd))
    except (OSError, RuntimeError, UnicodeError) as exc:
        raise ValueError(f"sysfs: could not read physical block topology: {exc}") from exc


def _scan(tree):
    disks, devnums = {}, set()
    names = tree.children(("class", "block"))
    for name in names:
        if _WHOLE.fullmatch(name):
            node, devnum = _validate_block(tree, name)
            disks[name] = _disk(tree, name, node, devnum)
    parts = {name: {} for name in disks}
    for name in names:
        child = _child_name(name)
        if child is None:
            continue
        parent, index = child
        if parent not in disks:
            raise ValueError(f"sysfs: {name} has no whole-disk class entry")
        node, devnum = _validate_block(tree, name)
        parts[parent][name] = _partition(tree, name, node, devnum, disks[parent], index)
    for name, disk in disks.items():
        children = {child for child in tree.children(disk.node.path)
                    if _child_name(child) is not None}
        if children != parts[name].keys():
            raise ValueError(f"sysfs: {name} physical and class partition listings differ")
        for devnum in (disk.devnum, *(part.devnum for part in parts[name].values())):
            if devnum in devnums:
                raise ValueError(f"sysfs: duplicate devnum {devnum}")
            devnums.add(devnum)
    return _inode(os.fstat(tree.fd)), disks, parts


def _filesystem(probed):
    if type(probed) is not tuple or len(probed) != 2:
        raise ValueError("partition probe: expected (fstype, fat_id)")
    fstype, fat_id = probed
    match(fstype, r"[a-z0-9][a-z0-9._+-]{0,31}", "partition probe fstype")
    if fstype == "vfat":
        return fstype, match(fat_id, r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}",
                             "partition probe FAT ID").upper()
    if fstype in {"fat", "fat12", "fat16", "fat32", "msdos"}:
        raise ValueError("partition probe: report FAT filesystems as vfat")
    if fat_id is not None:
        raise ValueError("partition probe: non-vfat result cannot carry a FAT ID")
    return fstype, None


def collect_parent_snapshot(
    sys_root: Path, probe_partition: Callable[[str, str], tuple[str, str | None]],
) -> tuple[list[dict], dict[str, int]]:
    """Return parent rows and a same-snapshot mapping of /dev/partition to diskseq.

    Pass (/dev/kernel-name, major:minor) to the caller-owned partition probe.

    The callback returns ("vfat", FAT-ID) or (other-type, None). It must raise
    on I/O, ambiguous, or indeterminate results; ("unknown", None) means a
    positively determined absence of a filesystem signature. The callback
    owns safe opens and checking the actual device number of any opened node.
    A before/after topology check (including diskseq) is not a device lease.
    """
    before = _snapshot(sys_root)
    _, disks, parts = before
    rows, sequences = [], {}
    for name, disk in disks.items():
        if disk.medium is None or disk.diskseq is None:
            continue
        partitions = []
        for child, part in sorted(parts[name].items(), key=lambda item: item[1].index):
            device = f"/dev/{child}"
            fstype, fat_id = _filesystem(probe_partition(device, part.devnum))
            sequences[device] = disk.diskseq
            partitions.append(dict(device=device, devnum=part.devnum, index=part.index,
                                   fat_id=fat_id, fstype=fstype, start_sectors=part.start,
                                   sectors=part.size))
        rows.append(dict(**disk.medium, device=f"/dev/{name}", sectors=disk.sectors,
                         partitions=partitions))
    if _snapshot(sys_root) != before:
        raise ValueError("sysfs: physical block topology changed during partition probing")
    return rows, sequences


def collect_parents(
    sys_root: Path, probe_partition: Callable[[str, str], tuple[str, str | None]],
) -> list[dict]:
    """Return schema-1 observation rows; see collect_parent_snapshot for probe rules."""
    return collect_parent_snapshot(sys_root, probe_partition)[0]


def collect_disk_sequence(sys_root: Path, device: str, devnum: str) -> int:
    """Return the validated physical parent diskseq of an eligible partition."""
    match(device, r"/dev/(?:mmcblk[0-9]+p|sd[a-z]+)[0-9]+", "sysfs partition path")
    _devnum(devnum)
    name = device.removeprefix("/dev/")
    parent, _ = _child_name(name)
    before = _snapshot(sys_root)
    _, disks, parts = before
    disk = disks.get(parent)
    part = parts.get(parent, {}).get(name)
    if disk is None or disk.diskseq is None or part is None or part.devnum != devnum:
        raise ValueError("sysfs: partition path/devnum does not name an eligible physical disk")
    if _snapshot(sys_root) != before:
        raise ValueError("sysfs: physical block topology changed during disk sequence lookup")
    return disk.diskseq

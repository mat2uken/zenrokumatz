"""Read-only validation of X96Max boot data; never attach block devices."""
import gzip
import hashlib
import io
import os
from pathlib import Path
import stat
import struct
import subprocess
import zlib

from x96_fleet import ROOT, get_unit, match

LAB_INIT = ROOT / "board/x96max/common-stop-init"

MIB = 1 << 20
SHA = r"[0-9a-f]{64}"
BASENAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}"
UIMAGE = struct.Struct(">7I4B32s")


def regular(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"expected regular file: {path.name}")
    return path


def open_regular(path):
    # O_NONBLOCK avoids hanging on a FIFO switched in between stat and open.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"expected regular file: {path.name}")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def hash_file(path):
    result = hashlib.sha256()
    with open_regular(regular(path)) as source:
        for block in iter(lambda: source.read(MIB), b""):
            result.update(block)
    return result.hexdigest()


def plain_file(path, limit):
    with open_regular(regular(path)) as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"file too large: {path.name}")
    return data


def digest_member(directory_fd, name, cap, *, capture=False, size=None, prefix=0, private=False):
    """Hash one pinned regular member and optionally retain its bytes or prefix."""
    # Restrict the open to the already selected directory. No arbitrary paths,
    # special files, symlinks or secondary reads of the checked bytes.
    if Path(name).name != name or name in ("", ".", ".."):
        raise ValueError("invalid member basename")
    listed = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if not stat.S_ISREG(listed.st_mode) or not 1 <= listed.st_size <= cap:
        raise ValueError(f"invalid member: {name}")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as content:
        info = os.fstat(content.fileno())
        if ((listed.st_dev, listed.st_ino) != (info.st_dev, info.st_ino)
                or not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= cap):
            raise ValueError(f"invalid member: {name}")
        if private and info.st_mode & 0o077:
            raise ValueError(f"member permissions are not owner-only: {name}")
        if size is not None and info.st_size != size:
            raise ValueError(f"member length mismatch: {name}")
        remaining = info.st_size
        digest = hashlib.sha256()
        value = bytearray() if capture or prefix else None
        while remaining:
            block = content.read(min(MIB, remaining))
            if not block:
                raise ValueError(f"member shrank while checking: {name}")
            digest.update(block)
            remaining -= len(block)
            if value is not None:
                value.extend(block if capture else block[:max(0, prefix - len(value))])
        if content.read(1):
            raise ValueError(f"member grew while checking: {name}")
    return digest.hexdigest(), None if value is None else bytes(value)


def newc(data):
    """Return archive entries without extracting paths or making special files."""
    at, entries = 0, {}
    while at + 110 <= len(data) and data[at:at + 6] == b"070701":
        header = [int(data[n:n + 8], 16) for n in range(at + 6, at + 110, 8)]
        mode, size, namesize = header[1], header[6], header[11]
        position = at + 110
        name_end = position + namesize
        content = (name_end + 3) & ~3
        end = content + size
        at = (end + 3) & ~3
        if not 1 <= namesize <= 4096 or at > len(data) or data[name_end - 1] != 0:
            raise ValueError("truncated or invalid rootfs CPIO member")
        name = data[position:name_end - 1].decode().removeprefix("./")
        if name == "TRAILER!!!":
            if size or any(data[at:]):
                raise ValueError("extra data after rootfs CPIO trailer")
            return entries
        if name == "." and not size and stat.S_ISDIR(mode):
            continue
        if any(part in ("", ".", "..") for part in name.split("/")) or "\0" in name or name in entries:
            raise ValueError("invalid or duplicate rootfs CPIO member")
        entries[name] = (mode, memoryview(data)[content:end])
    raise ValueError("invalid rootfs CPIO or missing trailer")


def initial_rootfs(path):
    data = plain_file(path, 96 * MIB)
    if len(data) <= UIMAGE.size:
        raise ValueError("short rootfs uImage")
    magic, hcrc, _, length, _, _, dcrc, os_id, arch, kind, compression, _ = UIMAGE.unpack_from(data)
    payload = data[UIMAGE.size:]
    # Buildroot wraps an already compressed CPIO with mkimage -C none.
    if ((magic, os_id, arch, kind) != (0x27051956, 5, 22, 3) or compression != 0
            or not payload.startswith(bytes((0x1f, 0x8b)))):
        raise ValueError("rootfs is not a Buildroot legacy ARM64 gzip ramdisk")
    if zlib.crc32(data[:4] + bytes(4) + data[8:UIMAGE.size]) != hcrc:
        raise ValueError("rootfs uImage header CRC mismatch")
    if length != len(payload) or zlib.crc32(payload) != dcrc:
        raise ValueError("rootfs uImage payload size/CRC mismatch")
    with gzip.GzipFile(fileobj=io.BytesIO(payload)) as source:
        uncompressed = source.read(384 * MIB + 1)
    if len(uncompressed) > 384 * MIB:
        raise ValueError("uncompressed rootfs exceeds inspection limit")
    return payload, newc(uncompressed)


def check_kernel(path):
    with open_regular(regular(path)) as source:
        prefix = source.read(64)
        length = os.fstat(source.fileno()).st_size
    if prefix[56:60] != b"ARMd" or not 4096 <= length <= 0x08000000 - 0x01080000:
        raise ValueError("Image is not a bounded, uncompressed ARM64 kernel")
    load_size = struct.unpack_from("<Q", prefix, 16)[0]
    # The declared effective load size can exceed the file (e.g. BSS).
    if not length <= load_size <= 0x08000000 - 0x01080000:
        raise ValueError("ARM64 kernel has an invalid declared load size")


def check_dtb(path, board):
    def get(node, prop, type="s"):
        result = subprocess.run(["fdtget", "-t", type, str(regular(path)), node, prop],
                                check=False, capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            raise ValueError(f"missing or invalid DTB property: {node}:{prop}")
        return result.stdout.strip()

    memory = [int(value, 16) for value in get("/memory@0", "reg", "x").split()]
    ethernet = get("/aliases", "ethernet0")
    if (len(memory) != 4 or [memory[0] << 32 | memory[1], memory[2] << 32 | memory[3]] != board["memory"]
            or get("/", "model") != board["dt_model"]
            or get(ethernet, "phy-mode") != board["phy_mode"]):
        raise ValueError("DTB model, RAM or PHY does not match registered board")
    # The SM1 DTB inherits the G12A root compatible, so check the decoder node itself.
    paths = ["/"]
    while paths:
        parent = paths.pop()
        result = subprocess.run(["fdtget", "-l", str(path), parent], check=True,
                                capture_output=True, text=True, timeout=5)
        for node in result.stdout.splitlines():
            child = parent.rstrip("/") + "/" + node
            if node == "video-decoder@ff620000":
                if get(child, "compatible") != board["vdec"]:
                    raise ValueError("DTB decoder does not match registered board")
                return
            if node == "soc" or node.startswith("bus@") or node.startswith("apb@"):
                paths.append(child)
    raise ValueError("DTB decoder node not found")


def legacy_sums(path):
    return parse_sums(plain_file(path, 64 * 1024))


def parse_sums(raw):
    members = {}
    for line in raw.decode("ascii").splitlines():
        parts = line.split()
        if len(parts) != 2:
            raise ValueError("malformed SHA256SUMS")
        digest, name = parts
        name = name.removeprefix("./")
        match(name, BASENAME, "manifest filename")
        match(digest, SHA, "manifest SHA")
        if name.casefold() in (key.casefold() for key in members):
            raise ValueError("duplicate SHA256SUMS member")
        members[name] = digest
    return members


def archive_text(entries, name):
    mode, data = entries.get(name, (0, b""))
    if not stat.S_ISREG(mode) or len(data) > 64 * 1024:
        raise ValueError(f"missing or invalid CPIO member: {name}")
    return bytes(data).decode()


def check_lab_init(entries):
    if archive_text(entries, "init") != LAB_INIT.read_text(encoding="utf-8") or not entries["init"][0] & 0o111:
        raise ValueError("not the lab-only, stop-before-services init")
    if any(name in entries for name in ("sbin/init", "etc/init", "bin/init", "bin/sh",
                                        "usr/sbin/init", "usr/bin/init", "usr/bin/sh")):
        raise ValueError("lab rootfs contains a normal init or shell fallback")
    mode, data = entries.get("bin/busybox", (0, b""))
    if not stat.S_ISREG(mode) or not mode & 0o111 or bytes(data[:6]) != b"\x7fELF\x02\x01" or len(data) < 64:
        raise ValueError("lab rootfs lacks executable 64-bit BusyBox at /bin/busybox")
    if struct.unpack_from("<H", data, 18)[0] != 183:
        raise ValueError("lab BusyBox is not ARM64")


def verify_export(fleet, unit_id, directory):
    """Triage a legacy export. This function never approves flashing."""
    unit = get_unit(fleet, unit_id)
    board = fleet["boards"][unit["board"]]
    service = fleet["services"][unit["service"]]
    files = legacy_sums(directory / "SHA256SUMS")
    required = {"Image", "rootfs.cpio.uboot", "rootfs.cpio.gz", board["dtb"]}
    if not required <= files.keys():
        raise ValueError("manifest is missing required boot files: " + ", ".join(sorted(required - files.keys())))
    for name, digest in files.items():
        if hash_file(directory / name) != digest:
            raise ValueError(f"SHA-256 mismatch: {name}")
    check_kernel(directory / "Image")
    check_dtb(directory / board["dtb"], board)
    payload, entries = initial_rootfs(directory / "rootfs.cpio.uboot")
    if payload != plain_file(directory / "rootfs.cpio.gz", 96 * MIB):
        raise ValueError("separate gzip differs from actual uImage payload")
    channel = (service["channel"] if service["system"] == "terrestrial"
               else str(int(service["channel"][2:4])))
    settings = {}
    for line in archive_text(entries, "etc/default/pix-stream-linux").splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key in settings:
            raise ValueError("duplicate rootfs stream setting: " + key)
        settings[key] = value
    if (archive_text(entries, "etc/hostname").strip() != unit["hostname"]
            or settings.get("PIX_TUNER") != unit["tuner"]
            or settings.get("PIX_SYSTEM") != service["system"]
            or settings.get("PIX_CHANNEL") != channel):
        raise ValueError("boot rootfs identity or channel does not match selected unit")
    if fleet["tuners"][unit["tuner"]]["cfw"]:
        override = settings.get("PIX_CFW_CHANNEL", "")
        if service["system"] == "terrestrial":
            if override and override != channel:
                raise ValueError("CFW channel override does not match selected service")
        else:
            expected = f'{service["system"].upper()}{channel}/0x{service["tsid"]:04x}'
            configured = override or f'{service["system"].upper()}{channel}/{settings.get("PIX_SAT_TSID", "")}'
            if configured.lower() != expected.lower():
                raise ValueError("CFW channel/TSID does not match selected service")
    return {name: files[name] for name in sorted(required)}

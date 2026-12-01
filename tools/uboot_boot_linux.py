#!/usr/bin/env python3
"""Render unverified X96Max RAM-boot candidates without opening UART.

The CLI cannot execute live RAM or disk boot. Shared serial helpers are
available for other tools, but do not certify a unit, medium, or artifact.
"""
import argparse
import ipaddress
import os
import re
import select
import sys
import termios
import time
import tty

from x96_fleet import get_unit, load_fleet

UBOOT_PROMPT = re.compile(r"(?:=>|([A-Za-z0-9_.-]{3,})#)\s*$")
ANDROID_SHELL = re.compile(r"console:/\s*[#$]\s*$")

# The loaders print these when they could not read the card. Continuing would
# start the kernel from whatever happens to be in RAM.
FAILURES = ("** Bad device", "Wrong Image Format", "ERROR: can't get", "Failed to load",
            "Not a valid FAT", "Unable to read file", "No partition table",
            "File not found", "Bad Linux ARM64 Image magic", "TFTP error",
            "Retry count exceeded", "ERROR: reserving fdt memory region failed",
            "Wrong Ramdisk Image Format", "Ramdisk image is corrupt or invalid")


def _ramboot_profile(unit):
    if type(unit) is not int or not 1 <= unit:
        raise ValueError("RAM boot requires an explicit unit number")
    fleet = load_fleet()
    row = get_unit(fleet, f"unit{unit}")
    return row, fleet["boards"][row["board"]]


def ramboot_board_matches(text, unit):
    """Accept exactly one full aml_dt assignment, never a prompt name."""
    try:
        row, _ = _ramboot_profile(unit)
    except (OSError, ValueError):
        return False
    # Only CRLF framing is ignored; preserve every character of the assignment.
    # A second, even malformed, assignment makes the result ambiguous.
    lines = [line.removesuffix("\r") for line in text.split("\n")
             if re.match(r"^[ \t]*aml_dt(?:[= \t]|\r?$)", line)]
    return lines == [f"aml_dt={row['aml_dt']}"]


def ramboot_setup(server=None, ipaddr=None, unit=None, usb=False):
    """Build RAM-boot commands for an explicit unit; this does not run them."""
    row, board = _ramboot_profile(unit)
    uboot = board["uboot"]
    if server is not None and usb:
        raise ValueError("--tftp-server and --usb are mutually exclusive")
    if server is None and ipaddr is not None:
        raise ValueError("--ipaddr requires --tftp-server")

    dtb = board["dtb"]
    setup = [
        "printenv aml_dt",
        "setenv kernel_addr_r 0x01080000", "setenv fdt_addr_r 0x08000000",
        "setenv dtb_mem_addr 0x08000000", "setenv fdtaddr 0x08000000",
        "setenv ramdisk_addr_r 0x10000000",
    ]
    if server is not None:
        transport = "tftp"
        usb_init = uboot["usb_init_tftp"]
    else:
        transport = "usb" if usb else uboot["transport"]
        usb_init = transport == "usb" or uboot["usb_init"]
    if usb_init:
        setup += ["usb start", "sleep 3"]
    if transport == "tftp":
        server = ipaddress.IPv4Address(server)
        client = ipaddress.IPv4Address(row["ipv4"] if ipaddr is None else ipaddr)
        setup += [f"setenv ipaddr {client}", f"setenv serverip {server}"]
        load = "tftpboot"
    elif transport == "usb":
        load = "fatload usb 0:1"
    elif transport == "mmc":
        setup += ["setenv sddev 0", "mmc dev ${sddev}", "mmc rescan"]
        load = "fatload mmc ${sddev}:1"
    else:
        raise ValueError(f"unsupported RAM-boot transport: {transport!r}")
    setup += [
        f"{load} ${{kernel_addr_r}} Image",
        f"{load} ${{fdt_addr_r}} {dtb}",
        f"{load} ${{ramdisk_addr_r}} rootfs.cpio.uboot",
        "setenv bootargs 'console=ttyAML0,115200n8 earlycon rdinit=/init panic_on_oops=1 panic=8'",
    ]
    return setup, "booti ${kernel_addr_r} ${ramdisk_addr_r} ${fdt_addr_r}"


def open_port(dev):
    fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = termios.B115200
    attrs[5] = termios.B115200
    attrs[6][termios.VMIN] = 1
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


class Console:
    def __init__(self, fd, log):
        self.fd = fd
        self.log = log
        self.tail = ""

    def pump(self, seconds):
        """Reads for a while and returns what arrived."""
        got = ""
        end = time.time() + seconds
        while time.time() < end:
            # A shorter select timeout drains the kernel tty buffer more often.
            # At 0.1s the boot log of this kernel overflowed it and whole lines
            # were lost, which made the abort's call trace unreadable.
            r, _, _ = select.select([self.fd], [], [], 0.02)
            if not r:
                continue
            try:
                data = os.read(self.fd, 65536)
            except (BlockingIOError, OSError):
                continue
            if data:
                text = data.decode("utf-8", "replace")
                got += text
                self.tail = (self.tail + text)[-4000:]
                sys.stdout.write(text)
                sys.stdout.flush()
                if self.log:
                    self.log.write(data)
                    self.log.flush()
        return got


def catch_prompt(console, wait_seconds):
    """Press Enter to catch U-Boot; return None on timeout or Android."""
    deadline = time.time() + wait_seconds
    last = 0.0
    while True:
        if ANDROID_SHELL.search(console.tail):
            print("[boot] Android shell reached; stopping without reboot", file=sys.stderr)
            return None
        if UBOOT_PROMPT.search(console.tail):
            return "uboot"
        now = time.time()
        if not now < deadline:
            return None
        if now - last > 0.25:
            os.write(console.fd, b"\r")
            last = now
        console.pump(0.1)


def run(console, command, timeout=25.0):
    """Sends one line and waits for the prompt to come back."""
    # A prompt left by the preceding command is not completion evidence.
    console.tail = ""
    os.write(console.fd, (command + "\r").encode())
    start = time.time()
    console.pump(0.3)
    while time.time() - start < timeout:
        console.pump(0.2)
        if UBOOT_PROMPT.search(console.tail):
            return True
    return False


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Render unverified RAM-boot candidates without opening UART.",
        allow_abbrev=False,
    )
    ap.add_argument("--render-only", action="store_true",
                    help="display candidates only; no live execution")
    ap.add_argument("--ramboot", action="store_true", help="select the RAM-root candidate recipe")
    ap.add_argument("--unit", type=int, required=True, help="explicit registered unit number")
    transport = ap.add_mutually_exclusive_group()
    transport.add_argument("--tftp-server", help="render loads from this TFTP server IPv4")
    transport.add_argument("--usb", action="store_true", help="render loads from a FAT USB stick")
    ap.add_argument("--ipaddr", help="temporary TFTP client IPv4 (default: the unit's fleet IPv4)")
    args = ap.parse_args(argv)
    if not args.render_only:
        ap.error("live UART execution is disabled; use --render-only to inspect candidates")
    if not args.ramboot:
        ap.error("legacy disk boot is disabled; --render-only requires --ramboot")
    try:
        setup, _ = ramboot_setup(args.tftp_server, args.ipaddr, args.unit, args.usb)
    except (OSError, ValueError) as exc:
        ap.error(str(exc))

    print(f"# unit{args.unit}: unverified RAM-boot candidates; UART not opened.")
    print("# Not certified for execution. Live aml_dt, SHA-256 and media checks are not implemented in this CLI.")
    print(*setup, sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

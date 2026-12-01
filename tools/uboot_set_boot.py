#!/usr/bin/env python3
"""Read the environment at an already reached U-Boot prompt; never save it."""
import argparse
import os
import re
import select
import sys
import termios
import time
import tty

PROMPT = re.compile(r"[A-Za-z0-9_.\-]{3,}#\s*$")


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
    def __init__(self, fd):
        self.fd = fd
        self.buffer = ""

    def read_for(self, seconds, quiet=False):
        end = time.time() + seconds
        while time.time() < end:
            r, _, _ = select.select([self.fd], [], [], 0.15)
            if not r:
                continue
            try:
                data = os.read(self.fd, 16384)
            except (BlockingIOError, OSError):
                continue
            if data:
                text = data.decode("utf-8", "replace")
                self.buffer = (self.buffer + text)[-65536:]
                if not quiet:
                    sys.stdout.write(text)
                    sys.stdout.flush()

    def send(self, line):
        self.buffer = ""
        os.write(self.fd, (line + "\r").encode())

    def command(self, line, timeout=25.0):
        """Sends one line and waits for the U-Boot prompt to come back."""
        self.send(line)
        start = time.time()
        self.read_for(0.4, quiet=True)
        while time.time() - start < timeout:
            self.read_for(0.2, quiet=True)
            if PROMPT.search(self.buffer):
                return self.buffer
        return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--dev", required=True)
    parser.add_argument("--dump", required=True, help="new local output path")
    args = parser.parse_args()
    fd = open_port(args.dev)
    try:
        console = Console(fd)
        # A carriage return can repeat the last command on this vendor U-Boot.
        # Only read a prompt already emitted to this console; do not wake it.
        console.read_for(3, quiet=True)
        if not PROMPT.search(console.buffer):
            parser.exit(2, "ABORT: no fresh U-Boot prompt; no command sent.\n")
        output = console.command("printenv")
        if not output or "bootcmd=" not in output:
            parser.exit(2, "ABORT: U-Boot environment was not read.\n")
        with open(args.dump, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as handle:
            handle.write(output)
        return 0
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())

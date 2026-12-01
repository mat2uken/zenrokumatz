#!/usr/bin/env python3
"""Refuse the retired, unverified unit3 installer."""

def main():
    raise SystemExit("ABORT: legacy boot installation disabled; see docs/ram-rootfs.md.")


if __name__ == "__main__":
    main()

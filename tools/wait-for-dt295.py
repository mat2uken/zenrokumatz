#!/usr/bin/env python3
"""Refuse the retired active diagnostic."""

def main():
    raise SystemExit("ABORT: legacy active diagnostic disabled; see docs/ram-rootfs.md.")


if __name__ == "__main__":
    main()

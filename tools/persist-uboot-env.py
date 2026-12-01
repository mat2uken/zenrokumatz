#!/usr/bin/env python3
"""Refuse the old unverified U-Boot environment writer during migration."""

if __name__ == "__main__":
    raise SystemExit("ABORT: legacy saveenv disabled; a validated trial and separate promotion are required.")

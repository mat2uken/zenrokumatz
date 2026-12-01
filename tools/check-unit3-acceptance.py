#!/usr/bin/env python3
"""Retired entry point: no hardware or network access."""

import sys


def main():
    print("Retired: use python3 tools/x96_image.py --fleet <local-inventory> accept --unit unit3 "
          "for passive recording checks.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

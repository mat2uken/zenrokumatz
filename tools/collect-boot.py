#!/usr/bin/env python3
"""Read an already collected netdiag.txt file; never attach a disk."""
import argparse
from pathlib import Path

from x96_artifacts import plain_file


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--log", type=Path, required=True, help="local, previously collected text file")
    args = parser.parse_args(argv)
    try:
        text = plain_file(args.log, 256 * 1024).decode(errors="replace")
    except (OSError, ValueError) as exc:
        parser.exit(2, f"ABORT: {exc}\n")
    print(text, end="" if text.endswith("\n") else "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Offline candidate assembly and read-only X96Max checks; never write to a device."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import zlib

from x96_artifacts import verify_export
from x96_fleet import get_unit, load_fleet


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--fleet", type=Path, help="trusted local inventory; required for live recording checks")
    commands = parser.add_subparsers(dest="action", required=True)
    actions = (
        ("inspect", "print the registered expectations for one unit (no network)"),
        ("verify", "inspect an offline FAT candidate against separately pinned SHA-256 values"),
        ("package-lab", "assemble all-unit offline FAT candidates from one lab-only common export"),
        ("package-spare-lab", "assemble offline lab files with independently registered spare media IDs"),
        ("verify-spare-lab", "check an offline spare-bound lab file without approving deployment"),
        ("verify-lab-fleet", "recheck all lab images against independent release and common export pins"),
        ("verify-export", "inspect a legacy export; does not authorize writing it"),
        ("check-boot-fixture", "test boot evidence offline; never mount or authorize a real device"),
        ("check-rollback", "verify a private offline recovery backup without restoring it"),
        ("check-part-copy", "check a completed offline MP4 copy and its pinned NAS sidecar"),
        ("check-ts-copy", "identify video and audio PIDs for the registered SID in a local TS copy"),
        ("check-performance", "compare pinned offline performance reports for all three units"),
        ("check-backup-coverage", "compare pinned same-station recording intervals without opening media"),
        ("accept", "observe the existing recording via GET only (~40 seconds)"),
    )
    for name, summary in actions:
        command = commands.add_parser(name, help=summary, allow_abbrev=False)
        if name in ("package-lab", "package-spare-lab"):
            command.add_argument("--all", action="store_true", required=True, help="select the entire fleet")
            command.add_argument("--release", required=True)
            command.add_argument("--common", type=Path, required=True)
            command.add_argument("--output-root", type=Path, required=True)
        elif name not in ("check-performance", "verify-lab-fleet"):
            command.add_argument("--unit", required=True, metavar="unitN")
        if name in ("package-spare-lab", "verify-spare-lab"):
            command.add_argument("--registration", type=Path, required=True)
            command.add_argument("--registration-sha256", required=True)
            command.add_argument("--common-sums-sha256", required=True)
        if name in ("verify-spare-lab", "verify-lab-fleet"):
            command.add_argument("--common-sums", type=Path, required=True)
        if name == "verify-lab-fleet":
            command.add_argument("--release", required=True)
            command.add_argument("--root", type=Path, required=True)
            command.add_argument("--record-sha256", required=True)
            command.add_argument("--common-sums-sha256", required=True)
            command.add_argument("--registration", type=Path)
            command.add_argument("--registration-sha256")
        if name in ("verify", "verify-spare-lab"):
            command.add_argument("--release", required=True)
            command.add_argument("--image", type=Path, required=True)
            command.add_argument("--image-sha256", required=True)
            command.add_argument("--manifest-sha256", required=True)
        elif name == "verify-export":
            command.add_argument("--export", type=Path, required=True)
        elif name == "check-boot-fixture":
            command.add_argument("--release", required=True)
            command.add_argument("--os-id", required=True, help="expected OS ID from the immutable rootfs")
            command.add_argument("--manifest-sha256", required=True, help="independent manifest SHA-256")
            command.add_argument("--cmdline-file", type=Path, required=True)
            command.add_argument("--observation-file", type=Path, required=True)
            command.add_argument("--fixture-directory", type=Path, required=True)
            command.add_argument("--openssl", type=Path, required=True, help="trusted absolute OpenSSL path")
        elif name == "check-rollback":
            command.add_argument("--old-release", required=True)
            command.add_argument("--manifest-sha256", required=True, help="independent rollback manifest SHA-256")
            command.add_argument("--backup", type=Path, required=True)
            command.add_argument("--root-start-sectors", type=int, help="independently recorded ext4 start (512-byte sectors)")
            command.add_argument("--root-length-sectors", type=int, help="independently recorded ext4 length (512-byte sectors)")
            command.add_argument("--openssl", type=Path, required=True, help="trusted absolute OpenSSL path")
        elif name == "check-part-copy":
            command.add_argument("--mp4", type=Path, required=True)
            command.add_argument("--mp4-sha256", required=True)
            command.add_argument("--sidecar", type=Path, required=True)
            command.add_argument("--sidecar-sha256", required=True)
            command.add_argument("--event-id", type=int, required=True,
                                 help="expected event ID from independently saved matching EIT evidence")
            command.add_argument("--ffprobe", type=Path, required=True,
                                 help="trusted absolute ffprobe path with the seekable fd protocol")
        elif name == "check-ts-copy":
            command.add_argument("--ts", type=Path, required=True)
            command.add_argument("--ts-sha256", required=True)
            command.add_argument("--eit-watch", type=Path, help="trusted absolute eit_watch with offline inspection")
            command.add_argument("--at-ms", type=int, help="recorded capture time in Unix milliseconds, for EIT")
            command.add_argument("--ffprobe", type=Path, required=True,
                                 help="trusted absolute ffprobe path with the seekable fd protocol")
        elif name == "check-backup-coverage":
            command.add_argument("--report", type=Path, required=True)
            command.add_argument("--report-sha256", required=True)
            command.add_argument("--window-start-ms", type=int, required=True)
            command.add_argument("--window-end-ms", type=int, required=True)
            command.add_argument("--overlap-ms", type=int, required=True)
            command.add_argument("--alternate-recorder", required=True)
        elif name == "check-performance":
            command.add_argument("--baseline", type=Path, required=True)
            command.add_argument("--baseline-sha256", required=True)
            command.add_argument("--candidate", type=Path, required=True)
            command.add_argument("--candidate-sha256", required=True)
            command.add_argument("--scenario-sha256", required=True)
    args = parser.parse_args(argv)

    try:
        if args.action == "accept" and args.fleet is None:
            raise ValueError("accept requires --fleet with a trusted local inventory")
        fleet = load_fleet(args.fleet) if args.fleet is not None else load_fleet()
        if args.action == "package-lab":
            from x96_package import package
            result = package(fleet, args.release, args.common, args.output_root)
        elif args.action in ("package-spare-lab", "verify-spare-lab"):
            from x96_artifacts import plain_file
            from x96_spare_registration import MAX_REGISTRATION
            options = {"registration": plain_file(args.registration, MAX_REGISTRATION),
                       "registration_sha256": args.registration_sha256, "common_sums_sha256": args.common_sums_sha256}
            if args.action == "package-spare-lab":
                from x96_package import package_spare_lab
                result = package_spare_lab(fleet, args.release, args.common, args.output_root, **options)
            else:
                from x96_release import verify_spare_lab
                result = verify_spare_lab(fleet, args.unit, args.release, args.image,
                                          args.image_sha256, args.manifest_sha256,
                                          common_sums=plain_file(args.common_sums, 64 * 1024), **options)
        elif args.action == "verify-lab-fleet":
            from x96_artifacts import plain_file
            from x96_lab_fleet import verify_lab_fleet
            from x96_spare_registration import MAX_REGISTRATION
            registration = plain_file(args.registration, MAX_REGISTRATION) if args.registration is not None else None
            result = verify_lab_fleet(fleet, args.release, args.root, record_sha256=args.record_sha256,
                                      common_sums=plain_file(args.common_sums, 64 * 1024),
                                      common_sums_sha256=args.common_sums_sha256, registration=registration,
                                      registration_sha256=args.registration_sha256)
        elif args.action == "inspect":
            unit = get_unit(fleet, args.unit)
            result = {"unit": args.unit, "inventory_only": True, "write_authorized": False,
                      "expected": unit, "board": fleet["boards"][unit["board"]],
                      "tuner": fleet["tuners"][unit["tuner"]],
                      "service": fleet["services"][unit["service"]]}
        elif args.action == "verify":
            from x96_release import verify_release
            result = verify_release(fleet, args.unit, args.release, args.image,
                                    args.image_sha256, args.manifest_sha256)
        elif args.action == "verify-export":
            result = {"unit": args.unit, "write_authorized": False,
                      "scope": "legacy export contents only, not a verified FAT image",
                      "sha256": verify_export(fleet, args.unit, args.export)}
        elif args.action == "check-boot-fixture":
            from x96_artifacts import plain_file
            from x96_boot import check_handoff, parse_object, verify_boot_fixture
            cmdline = plain_file(args.cmdline_file, 4096).decode("ascii")
            check_handoff(fleet, args.unit, args.release, args.os_id, args.manifest_sha256, cmdline)
            observation = parse_object(plain_file(args.observation_file, 256 * 1024), "observation fixture")
            result = verify_boot_fixture(fleet, args.unit, args.release, args.os_id,
                                         args.manifest_sha256, cmdline, observation, args.fixture_directory,
                                         openssl_path=args.openssl)
        elif args.action == "check-rollback":
            from x96_rollback import verify_rollback_backup
            geometry = None
            if args.root_start_sectors is not None or args.root_length_sectors is not None:
                geometry = {"start_sectors": args.root_start_sectors, "sectors": args.root_length_sectors}
            result = verify_rollback_backup(fleet, args.unit, args.old_release, args.manifest_sha256, args.backup,
                                            openssl_path=args.openssl, root_geometry=geometry)
        elif args.action == "check-part-copy":
            from x96_artifacts import MIB, plain_file
            from x96_part_av import check_part_av
            from x96_part_metadata import check_part_metadata
            try:
                sidecar = plain_file(args.sidecar, MIB)
            except (OSError, ValueError):
                raise ValueError("expected a bounded regular sidecar copy") from None
            metadata = check_part_metadata(fleet, args.unit, sidecar, sidecar_sha256=args.sidecar_sha256,
                                           expected_event_id=args.event_id)
            av = check_part_av(args.mp4, mp4_sha256=args.mp4_sha256, ffprobe=args.ffprobe)
            result = {"metadata": metadata, "av": av, "write_authorized": False,
                      "deploy_authorized": False}
        elif args.action == "check-ts-copy":
            from x96_ts_copy import check_ts_copy
            result = check_ts_copy(fleet, args.unit, args.ts, ts_sha256=args.ts_sha256, ffprobe=args.ffprobe,
                                   eit_watch=args.eit_watch, at_ms=args.at_ms)
        elif args.action == "check-backup-coverage":
            from x96_artifacts import plain_file
            from x96_backup_coverage import MAX_BACKUP_REPORT, check_backup_coverage
            try:
                report = plain_file(args.report, MAX_BACKUP_REPORT)
            except (OSError, ValueError):
                raise ValueError("expected a bounded regular backup report") from None
            result = check_backup_coverage(fleet, args.unit, report, report_sha256=args.report_sha256,
                                           window_start_ms=args.window_start_ms, window_end_ms=args.window_end_ms,
                                           overlap_ms=args.overlap_ms, alternate_recorder=args.alternate_recorder)
        elif args.action == "check-performance":
            from x96_artifacts import plain_file
            from x96_perf import MAX_REPORT, compare_performance
            result = compare_performance(fleet, plain_file(args.baseline, MAX_REPORT),
                                         plain_file(args.candidate, MAX_REPORT),
                                         baseline_sha256=args.baseline_sha256,
                                         candidate_sha256=args.candidate_sha256, scenario_sha256=args.scenario_sha256)
        else:
            from x96_acceptance import check_recording
            result = check_recording(fleet, args.unit)
    except (ValueError, OSError, EOFError, zlib.error, subprocess.SubprocessError) as exc:
        print(f"ABORT: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    verdict_fields = {"check-performance": "passed", "check-backup-coverage": "coverage_passed"}
    field = verdict_fields.get(args.action)
    return 3 if field is not None and not result[field] else 0


if __name__ == "__main__":
    raise SystemExit(main())

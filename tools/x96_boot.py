"""Exercise early-boot evidence checks offline; never mount or start services."""
from contextlib import ExitStack
from functools import partial
import hashlib
import json
import os
import stat

from x96_artifacts import MIB, SHA, digest_member
from x96_block_fd import validate_block_fd
from x96_boot_keys import verify_dropbear_host_key
from x96_boot_observation import LinuxBootSelection, check_observation, parse_handoff
from x96_fleet import get_unit, match
from x96_mount_evidence import (check_mount_evidence, check_mount_target, check_mount_unchanged,
                                open_mount_target, parse_fd_mount_id)
from x96_provision import MAX_DOCUMENT_BYTES, validate_provision
from x96_release import MANIFEST, RELEASE, check_release_metadata

LIMITS = {"kernel": 112 * MIB, "dtb": 512 * 1024, "rootfs": 96 * MIB,
          "config": MAX_DOCUMENT_BYTES}
FAT_PAYLOAD_LIMIT = 124 * MIB  # Leave room for the fixed 128 MiB FAT layout and metadata.


def parse_object(raw, label):
    def unique(pairs):
        data = {}
        for key, value in pairs:
            if key in data:
                raise ValueError("duplicate key")
            data[key] = value
        return data

    def nonfinite(_):
        raise ValueError("non-finite value")

    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=nonfinite)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"invalid or duplicate fields in {label}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"expected object in {label}")
    return data


def check_handoff(fleet, unit_id, release, os_id, manifest_pin, cmdline):
    get_unit(fleet, unit_id)
    match(release, RELEASE, "release")
    match(os_id, SHA, "trusted rootfs OS ID")
    match(manifest_pin, SHA, "independent manifest SHA-256")
    handoff = parse_handoff(cmdline)
    if (handoff["unit"], handoff["release"], handoff["manifest_sha256"]) != (unit_id, release, manifest_pin):
        raise ValueError("boot handoff differs from the independent release record")
    return handoff


def _read_pinned_bundle(fd, fleet, unit_id, release, os_id, manifest_pin):
    digest, raw = digest_member(fd, MANIFEST, 64 * 1024, capture=True)
    if digest != manifest_pin:
        raise ValueError("boot manifest differs from the independent SHA-256")
    data = parse_object(raw, "boot manifest")
    _, names = check_release_metadata(data, fleet, unit_id, release)
    if data["os_id"] != os_id:
        raise ValueError("manifest OS ID differs from the running rootfs ID")
    if len(raw) + sum(entry["bytes"] for entry in data["files"].values()) > FAT_PAYLOAD_LIMIT:
        raise ValueError("boot members exceed the FAT payload budget")
    expected = {MANIFEST, *names.values()}
    with os.scandir(fd) as listing:
        for entry in listing:
            if entry.name not in expected:
                raise ValueError("unexpected or duplicate boot member")
            expected.remove(entry.name)
    if expected:
        raise ValueError("missing boot member")
    bundle = None
    for role, name in names.items():
        entry = data["files"][role]
        digest, value = digest_member(fd, name, LIMITS[role],
                                      capture=(role == "config"), size=entry["bytes"])
        if digest != entry["sha256"]:
            raise ValueError(f"boot member SHA-256 mismatch: {role}")
        if role == "config":
            bundle = value
    return bundle


def _verify_members(fd, fleet, unit_id, release, os_id, manifest_pin, openssl_path):
    bundle = _read_pinned_bundle(fd, fleet, unit_id, release, os_id, manifest_pin)
    validate_provision(fleet, unit_id, release, os_id, bundle,
                       verify_host_key=partial(verify_dropbear_host_key, openssl_path=openssl_path))


def _fixture_result(fleet, unit_id, release, os_id, manifest_pin, device, scope):
    return {"unit": unit_id, "release": release, "os_id": os_id,
            "manifest_sha256": manifest_pin, "medium": device, "tuner": get_unit(fleet, unit_id)["tuner"],
            "scope": scope, "boot_authorized": False, "write_authorized": False,
            "service_start_authorized": False}


def verify_boot_fixture(fleet, unit_id, release, os_id, manifest_pin, cmdline, observation, directory, *, openssl_path):
    """Check the supplied Linux observations and files, not the live machine."""
    handoff = check_handoff(fleet, unit_id, release, os_id, manifest_pin, cmdline)
    device = check_observation(fleet, handoff, observation)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _verify_members(fd, fleet, unit_id, release, os_id, manifest_pin, openssl_path)
    finally:
        os.close(fd)
    return _fixture_result(fleet, unit_id, release, os_id, manifest_pin, device,
                           "fixture only; no evidence of live device, mount, handoff origin or running code")


def check_boot_selection(fleet, handoff, selection):
    if not isinstance(selection, LinuxBootSelection):
        raise ValueError("expected Linux media selection with its disk sequence")
    device = check_observation(fleet, handoff, selection.observation)
    if (device != {"device": selection.device, "devnum": selection.devnum}
            or type(selection.disk_sequence) is not int or not 1 <= selection.disk_sequence < 2**64):
        raise ValueError("Linux media selection is inconsistent")
    return device


def compile_pinned_runtime_files(fd, fleet, unit_id, release, os_id, manifest_pin, *,
                                 approved_network, openssl_path):
    from x96_runtime_files import compile_runtime_files

    bundle = _read_pinned_bundle(fd, fleet, unit_id, release, os_id, manifest_pin)
    return compile_runtime_files(fleet, unit_id, release, os_id, bundle, approved_network=approved_network,
                                 verify_host_key=partial(verify_dropbear_host_key, openssl_path=openssl_path))


def _same_filesystem(left_fd, right_fd):
    return os.fstat(left_fd).st_dev == os.fstat(right_fd).st_dev


def _fd_devnum(fd):
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("expected an open directory")
    return f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"


def verify_bound_boot_fixture(fleet, unit_id, release, os_id, manifest_pin, cmdline, selection,
                              directory_fd, *, block_fd, target, sample_mount, openssl_path,
                              stage_fd=None, approved_network=None, stage_mount_target=None):
    """Run the checks with a caller-supplied block FD and directory FD.

    ``sample_mount(fd, root_fd, device, devnum)`` returns saved mountinfo,
    each directory FD's fdinfo, and a fresh parent diskseq from sysfs. Keep
    both FDs open; the block FD is checked independently of the sysfs sample.
    It never opens or mounts a block device and cannot vouch for sample origin.
    If asked to stage, it writes only to the separate private fixture FD after
    checking independent network policy and confirming both source FDs again.
    Supply stage_mount_target to also require a separately mounted, private,
    noswap tmpfs; that still does not enable init or services.
    """
    handoff = check_handoff(fleet, unit_id, release, os_id, manifest_pin, cmdline)
    device = check_boot_selection(fleet, handoff, selection)
    if type(block_fd) is not int or type(directory_fd) is not int or block_fd < 0 or directory_fd < 0:
        raise ValueError("expected already-open block and directory FDs")
    if (stage_fd is None) != (approved_network is None):
        raise ValueError("runtime fixture FD and independent network policy must be supplied together")
    if stage_mount_target is not None:
        if stage_fd is None:
            raise ValueError("RAM fixture mount target requires a destination FD")
        check_mount_target(stage_mount_target)
    if stage_fd is not None and (type(stage_fd) is not int or stage_fd < 0 or stage_fd in (directory_fd, block_fd)):
        raise ValueError("runtime fixture requires a separate destination FD")
    staged = None
    with ExitStack() as held:
        fd = os.dup(directory_fd)
        held.callback(os.close, fd)
        block = os.dup(block_fd)
        held.callback(os.close, block)
        if stage_fd is not None:
            destination = os.dup(stage_fd)
            held.callback(os.close, destination)
            if _same_filesystem(destination, fd):
                raise ValueError("runtime fixture must not share the source mount device")

        def measure():
            validate_block_fd(selection, block)
            with open_mount_target(target) as root_fd:
                given, root = os.fstat(fd), os.fstat(root_fd)
                if (given.st_dev, given.st_ino) != (root.st_dev, root.st_ino):
                    raise ValueError("open directory is not the mount target")
                mountinfo, fdinfo, root_fdinfo, sequence = sample_mount(
                    fd, root_fd, device["device"], device["devnum"])
                if parse_fd_mount_id(root_fdinfo) != parse_fd_mount_id(fdinfo):
                    raise ValueError("open directory and mount target have different mount IDs")
                return check_mount_evidence(mountinfo, fdinfo, target=target, **device,
                                            fd_devnum=_fd_devnum(fd), disk_sequence=sequence)

        before = measure()
        if before.disk_sequence != selection.disk_sequence:
            raise ValueError("selected medium changed before reading")
        if stage_fd is None:
            _verify_members(fd, fleet, unit_id, release, os_id, manifest_pin, openssl_path)
        else:
            from x96_runtime_stage import stage_runtime_fixture, stage_runtime_ram_fixture
            files = compile_pinned_runtime_files(fd, fleet, unit_id, release, os_id, manifest_pin,
                                                 approved_network=approved_network, openssl_path=openssl_path)
        check_mount_unchanged(before, measure())
        if stage_mount_target is not None:
            staged = stage_runtime_ram_fixture(destination, files, mount_target=stage_mount_target)
        elif stage_fd is not None:
            staged = stage_runtime_fixture(destination, files)
    outcome = _fixture_result(fleet, unit_id, release, os_id, manifest_pin, device,
                              "fixture only; FD and mount samples checked, provenance not established")
    if staged is not None:
        outcome["runtime_fixture"] = staged
    return outcome

"""Compose the Linux lab mount and RAM stages; never enable init or services."""
from x96_boot import check_boot_selection, check_handoff, compile_pinned_runtime_files
from x96_linux_mount_fixture import mounted_vfat_fixture
from x96_ram_evidence import verify_ram_stage_fd
from x96_runtime_stage import stage_runtime_ram_fixture


def prepare_live_boot_fixture(fleet, unit_id, release, os_id, manifest_pin, cmdline, selection, *,
                              block_fd, media_target, outside_namespace, ram_fd, ram_target,
                              approved_network, openssl_path):
    """Prepare fixture files only after the checked FAT mount is normally released.

    Uses a caller-held read-only block FD and two caller-owned dedicated targets
    in a stable, isolated Linux namespace. Does not scan or open a raw device,
    prove who loaded the running kernel, mount RAM, or authorize boot.
    """
    handoff = check_handoff(fleet, unit_id, release, os_id, manifest_pin, cmdline)
    check_boot_selection(fleet, handoff, selection)
    ram_before = verify_ram_stage_fd(ram_fd, target=ram_target)
    with mounted_vfat_fixture(selection, block_fd, target=media_target, outside_namespace=outside_namespace) as fd:
        files = compile_pinned_runtime_files(fd, fleet, unit_id, release, os_id, manifest_pin,
                                             approved_network=approved_network, openssl_path=openssl_path)
    if verify_ram_stage_fd(ram_fd, target=ram_target) != ram_before:
        raise ValueError("boot fixture: RAM target changed during media processing")
    return stage_runtime_ram_fixture(ram_fd, files, mount_target=ram_target)

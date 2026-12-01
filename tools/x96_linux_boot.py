"""Compose saved Linux evidence; does not discover, mount or open any raw media."""
from pathlib import Path

from x96_boot_observation import LinuxBootSelection, check_observation
from x96_fleet import get_unit
from x96_linux_board import collect_board
from x96_linux_media import collect_parent_snapshot
from x96_runtime_dt import check_runtime_dt


def select_linux_boot_fixture(fleet, handoff, *, sys_root: Path, proc_root: Path, probe_partition):
    """Return one selected partition and the diskseq from the same media snapshot.

    The caller provides filesystem roots and owns its read-only filesystem probe.
    A selected device name or positive result is not permission to open, mount or
    write any actual device. A caller must still validate the independently
    pinned handoff and bind any future open to the selected kernel device.
    """
    board = collect_board(sys_root, proc_root)
    parents, sequences = collect_parent_snapshot(sys_root, probe_partition)
    if collect_board(sys_root, proc_root) != board:
        raise ValueError("Linux evidence: board or boot state changed during media probe")
    observation = {**board, "parents": parents}
    selected = check_observation(fleet, handoff, observation)
    board_expected = fleet["boards"][get_unit(fleet, handoff["unit"])["board"]]
    if check_runtime_dt(sys_root, board_expected) is None:
        raise ValueError("Linux evidence: runtime device tree differs from the inventory")
    sequence = sequences.get(selected["device"])
    if type(sequence) is not int or not 1 <= sequence < 2**64:
        raise ValueError("Linux evidence: selected partition lacks a valid disk sequence")
    return LinuxBootSelection(observation, selected["device"], selected["devnum"], sequence)

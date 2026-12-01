import sys
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import test_x96_boot_observation as observation
import test_x96_linux_board as board_fixture
import test_x96_linux_media as media_fixture
from test_x96_runtime_dt import write_saved_runtime_dt
from x96_linux_boot import select_linux_boot_fixture


class LinuxBootSelectionTests(unittest.TestCase):
    def setUp(self):
        fixture = observation.BootObservation()
        fixture.setUp()
        self.fleet = fixture.fleet
        self.handoff, self.board = fixture.fixture("unit3")
        self.parents = self.board.pop("parents")
        self.sequences = {"/dev/mmcblk1p1": 99, "/dev/mmcblk1p2": 99}

    def select(self, board_reads=None, sequences=None, *, runtime_result=True):
        if board_reads is None:
            board_reads = (self.board, self.board)
        if sequences is None:
            sequences = self.sequences
        with (patch("x96_linux_boot.collect_board", side_effect=board_reads),
              patch("x96_linux_boot.collect_parent_snapshot", return_value=(self.parents, sequences)),
              patch("x96_linux_boot.check_runtime_dt", return_value={} if runtime_result else None)):
            return select_linux_boot_fixture(self.fleet, self.handoff, sys_root=Path("saved/sys"),
                                             proc_root=Path("saved/proc"), probe_partition=object())

    def test_returns_selected_parent_generation_from_same_snapshot(self):
        result = self.select()
        self.assertEqual((result.device, result.devnum, result.disk_sequence), ("/dev/mmcblk1p1", "179:33", 99))
        self.assertEqual(result.observation["parents"], self.parents)

    def test_unstable_board_stops_before_media_is_accepted(self):
        with self.assertRaisesRegex(ValueError, "board or boot state changed"):
            self.select((self.board, dict(self.board, root_fs="ext4")))

    def test_all_three_units_from_one_saved_sysfs_and_procfs_per_unit(self):
        for index, values in enumerate(board_fixture.UNITS, 1):
            name = f"unit{index}"
            with self.subTest(unit=name):
                physical = media_fixture.LinuxMedia()
                self.addCleanup(physical.doCleanups)
                physical.setUp()
                saved = board_fixture.Fixture(physical.root.parent, values)
                spec = self.fleet["boards"][self.fleet["units"][name]["board"]]
                write_saved_runtime_dt(physical.root, spec["dt_model"], spec["memory"], spec["vdec"])
                disk = {unit: (parent, part, devnum)
                        for unit, parent, part, devnum in physical.unit_disks()}[name]
                parent, part, devnum = disk
                handoff, _ = self._observer().fixture(name)
                selected = select_linux_boot_fixture(self.fleet, handoff, sys_root=physical.root,
                                                     proc_root=saved.root / "proc",
                                                     probe_partition=physical.probe)
                self.assertEqual((selected.device, selected.devnum), (f"/dev/{part.name}", devnum))
                self.assertEqual(selected.disk_sequence, int((parent / "diskseq").read_text()))

    def _observer(self):
        test = observation.BootObservation()
        test.fleet = self.fleet
        return test

    def test_wrong_runtime_device_tree_rejects_an_otherwise_matching_board(self):
        with self.assertRaisesRegex(ValueError, "runtime device tree differs"):
            self.select(runtime_result=False)

    def test_sequence_is_required_for_the_exact_partition(self):
        for seq in ({}, {"/dev/mmcblk1p2": 99}, {"/dev/mmcblk1p1": True}):
            with self.subTest(seq=seq), self.assertRaisesRegex(ValueError, "valid disk sequence"):
                self.select(sequences=seq)


if __name__ == "__main__":
    unittest.main()

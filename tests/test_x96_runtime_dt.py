import itertools
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import load_json, validate_fleet
from x96_runtime_dt import check_runtime_dt


DT = "firmware/devicetree/base"
MEMORY = "memory@0"
VDEC = "soc/video-decoder@ff620000"
USB = "soc/usb@ffe09000"
DWC3 = USB + "/usb@ff500000"
DWC2 = USB + "/usb@ff400000"

# Properties transcribed using fdtget from the three cached production DTBs.
# Do not derive expected fixture contents from fleet.json or require the cache
# (which is not checked in) to run these tests.
UNITS = {
    "unit1": ("X96Max_P (G12A, 2 GiB, internal Ethernet PHY)", (0, 0x80000000), "amlogic,g12a-vdec"),
    "unit2": ("X96Max_P (G12A, 4 GiB, external Ethernet PHY)", (0x100000, 0xf5700000), "amlogic,g12a-vdec"),
    "unit3": ("X96Max_P (SM1, 4 GiB, external Ethernet PHY)", (0x100000, 0xf5700000), "amlogic,sm1-vdec"),
}


def _put(base, name, value):
    path = base / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)
    return path


def write_saved_runtime_dt(sys_root, model, memory, vdec):
    """Write a fixture in the binary property layout exported by Linux OF."""
    base = sys_root / DT
    properties = {
        "model": model.encode("ascii") + b"\x00",
        "compatible": b"amediatech,x96-max\x00amlogic,g12a\x00",
        "#address-cells": struct.pack(">I", 2),
        "#size-cells": struct.pack(">I", 2),
        "soc/compatible": b"simple-bus\x00",
        "soc/#address-cells": struct.pack(">I", 2),
        "soc/#size-cells": struct.pack(">I", 2),
        "soc/ranges": b"",
        f"{USB}/#address-cells": struct.pack(">I", 2),
        f"{USB}/#size-cells": struct.pack(">I", 2),
        f"{USB}/ranges": b"",
        f"{VDEC}/reg": struct.pack(">QQQQ", 0xff620000, 0x10000, 0xffd0e180, 0xe4),
        f"{USB}/reg": struct.pack(">QQ", 0xffe09000, 0xa0),
        f"{DWC3}/reg": struct.pack(">QQ", 0xff500000, 0x100000),
        f"{MEMORY}/device_type": b"memory\x00",
        f"{MEMORY}/reg": struct.pack(">QQ", *memory),
        f"{VDEC}/compatible": vdec.encode("ascii") + b"\x00",
        f"{USB}/compatible": b"amlogic,meson-g12a-usb-ctrl\x00",
        f"{USB}/status": b"okay\x00",
        f"{USB}/dr_mode": b"host\x00",
        f"{DWC3}/compatible": b"snps,dwc3\x00",
        f"{DWC3}/dr_mode": b"host\x00",
        f"{DWC2}/compatible": b"amlogic,meson-g12a-usb\x00snps,dwc2\x00",
        f"{DWC2}/dr_mode": b"host\x00",
    }
    for name, value in properties.items():
        _put(base, name, value)
    return base


class RuntimeDtTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fleet = validate_fleet(load_json(ROOT / "board/x96max/fleet.json"))
        cls.boards = {unit: fleet["boards"][fleet["units"][unit]["board"]] for unit in UNITS}

    def fixture(self, unit="unit3"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sys_root = Path(tmp.name) / "sys"
        return sys_root, write_saved_runtime_dt(sys_root, *UNITS[unit])

    def test_three_saved_dt_layouts(self):
        for unit, (model, memory, vdec) in UNITS.items():
            with self.subTest(unit=unit):
                sys_root, _ = self.fixture(unit)
                self.assertEqual(check_runtime_dt(sys_root, self.boards[unit]), {
                    "dt_model": model, "memory": list(memory), "vdec": vdec, "usb_host": True,
                })

    def test_rejects_all_six_wrong_board_directions(self):
        for saved_unit, expected_unit in itertools.permutations(UNITS, 2):
            with self.subTest(saved=saved_unit, expected=expected_unit):
                sys_root, _ = self.fixture(saved_unit)
                self.assertIsNone(check_runtime_dt(sys_root, self.boards[expected_unit]))

    def test_wrong_ambiguous_or_missing_decoder_despite_correct_model(self):
        for path, value in (
            (f"{VDEC}/compatible", b"amlogic,g12a-vdec\x00"),
            (f"{VDEC}/compatible", b"amlogic,sm1-vdec\x00amlogic,g12a-vdec\x00"),
            (f"{VDEC}/compatible", None),
            (f"{VDEC}/status", b"disabled\x00"),
            ("soc/bus@ffd00000/decoder@1/compatible", b"amlogic,g12a-vdec\x00"),
            (f"{VDEC}#1/compatible", b"amlogic,sm1-vdec\x00"),
        ):
            with self.subTest(path=path, value=value):
                sys_root, base = self.fixture()
                if value is None:
                    (base / path).unlink()
                else:
                    _put(base, path, value)
                self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))

    def test_usb_requires_enabled_host_mode_at_wrapper_child_and_ancestors(self):
        for path, value in (
            ("status", b"disabled\x00"),
            ("soc/status", b"fail\x00"),
            (f"{USB}/status", b"disabled\x00"),
            (f"{DWC3}/status", b"disabled\x00"),
            (f"{DWC3}/status", b"okay"),
            (f"{DWC3}/status", b"okay\x00ok\x00"),
            (f"{USB}/dr_mode", b"otg\x00"),
            (f"{DWC3}/dr_mode", b"peripheral\x00"),
            (f"{DWC3}/dr_mode", None),
            (f"{DWC3}/compatible", b"snps,dwc2\x00"),
        ):
            with self.subTest(path=path, value=value):
                sys_root, base = self.fixture()
                if value is None:
                    (base / path).unlink()
                else:
                    _put(base, path, value)
                self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))
        sys_root, base = self.fixture()
        _put(base, f"{DWC3}/status", b"ok\x00")
        self.assertIsNotNone(check_runtime_dt(sys_root, self.boards["unit3"]))

    def test_ambiguous_usb_wrapper_or_child_and_wrong_parent(self):
        for extra, compatible in (
            (f"{USB}#1", b"amlogic,meson-g12a-usb-ctrl\x00"),
            (f"{DWC3}#1", b"snps,dwc3\x00"),
            (f"{USB}/usb@ff501000", b"snps,dwc3\x00"),
            ("soc/usb@ff500000", b"snps,dwc3\x00"),
        ):
            with self.subTest(extra=extra):
                sys_root, base = self.fixture()
                _put(base, f"{extra}/compatible", compatible)
                _put(base, f"{extra}/status", b"disabled\x00")
                self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))
        sys_root, base = self.fixture()
        (base / DWC3).rename(base / "soc/usb@ff500000")
        self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))

    def test_memory_exact_high_low_and_typed_geometry(self):
        for path, value in (
            (f"{MEMORY}/reg", struct.pack(">QQ", 0, 0xf5700000)),
            (f"{MEMORY}/reg", struct.pack(">QQ", 0x100000, 0x80000000)),
            (f"{MEMORY}/reg", struct.pack(">QQ", 0x100000, 0xf5800000)),
            (f"{MEMORY}/reg", struct.pack(">QQ", 0x100100000, 0xf5700000)),
            (f"{MEMORY}/reg", struct.pack(">QQ", 0x100000, 0x1f5700000)),
            (f"{MEMORY}/reg", struct.pack("<QQ", *UNITS["unit3"][1])),
            (f"{MEMORY}/reg", struct.pack(">II", *UNITS["unit3"][1])),
            (f"{MEMORY}/reg", struct.pack(">QQQQ", *UNITS["unit3"][1], 0x100000000, 0x1000)),
            (f"{MEMORY}/reg", None),
            (f"{MEMORY}/device_type", b"memory\x00cpu\x00"),
            (f"{MEMORY}/linux,usable-memory", struct.pack(">QQ", 0x100000, 0x80000000)),
            ("#address-cells", struct.pack(">I", 1)),
            ("#size-cells", struct.pack("<I", 2)),
            ("#size-cells", None),
        ):
            with self.subTest(path=path, value=value):
                sys_root, base = self.fixture()
                if value is None:
                    (base / path).unlink()
                else:
                    _put(base, path, value)
                self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))

    def test_wrong_mmio_bus_or_boot_memory_override_is_not_accepted(self):
        for path, value in (
            (f"{VDEC}/reg", struct.pack(">QQQQ", 0xff620000, 0x10000, 0xffd0e180, 0xe0)),
            (f"{USB}/reg", struct.pack(">QQ", 0xffe09100, 0xa0)),
            (f"{DWC3}/reg", struct.pack(">QQ", 0xff500000, 0x80000)),
            ("soc/ranges", struct.pack(">QQQ", 0, 0xff000000, 0x1000000)),
            (f"{USB}/#size-cells", struct.pack(">I", 1)),
            ("chosen/linux,usable-memory-range", struct.pack(">QQ", 0x100000, 0x80000000)),
        ):
            with self.subTest(path=path):
                sys_root, base = self.fixture()
                _put(base, path, value)
                self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))

    def test_memory_node_name_and_ambiguity(self):
        sys_root, base = self.fixture()
        (base / MEMORY).rename(base / "memory")
        self.assertIsNotNone(check_runtime_dt(sys_root, self.boards["unit3"]))
        _put(base, f"{MEMORY}/device_type", b"memory\x00")
        _put(base, f"{MEMORY}/reg", struct.pack(">QQ", *UNITS["unit3"][1]))
        self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))
        sys_root, base = self.fixture()
        _put(base, "extra@10000/device_type", b"memory\x00")
        self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))

    def test_rejects_malformed_or_oversized_model(self):
        model = UNITS["unit3"][0].encode("ascii")
        for data in (model, model + b"\x00\x00", model + b"\x00elsewhere\x00", b"x" * 4096):
            with self.subTest(length=len(data)):
                sys_root, base = self.fixture()
                _put(base, "model", data)
                self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))

    def test_does_not_follow_saved_symlink_or_read_fifo_property(self):
        for path in (DT, DT + "/" + USB, DT + "/model"):
            with self.subTest(path=path):
                sys_root, _ = self.fixture()
                target = sys_root.parent / "outside"
                (sys_root / path).rename(target)
                (sys_root / path).symlink_to(target)
                self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))
        sys_root, base = self.fixture()
        status = base / DWC3 / "status"
        os.mkfifo(status)
        self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))
        alias = sys_root.parent / "sys-link"
        alias.symlink_to(sys_root)
        status.unlink()
        self.assertIsNone(check_runtime_dt(alias, self.boards["unit3"]))

    def test_entry_depth_and_missing_tree_fail_closed(self):
        sys_root, base = self.fixture()
        with patch("x96_runtime_dt._MAX_DT_ENTRIES", 4):
            self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))
        (base / ("extra/" * 33)).mkdir(parents=True)
        self.assertIsNone(check_runtime_dt(sys_root, self.boards["unit3"]))
        self.assertIsNone(check_runtime_dt(sys_root / "missing", self.boards["unit3"]))


if __name__ == "__main__":
    unittest.main()

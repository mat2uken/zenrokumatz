import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_linux_board import collect_board


# Root row from the saved x96max-p2 Linux 6.18.62 boot report.
RAM_ROOT = "1 1 0:2 / / rw - rootfs rootfs rw,size=1545872k,nr_inodes=386468\n"
OTHER_MOUNTS = ("24 1 0:22 / /proc rw,relatime - proc proc rw\n"
                "29 1 0:27 / /sys rw,relatime - sysfs sysfs rw\n")
SWAP_HEADER = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
UNITS = (
    ("G12A (S905X2)", "G12A", "X96Max_P (G12A, 2 GiB, internal Ethernet PHY)",
     "02:00:00:00:00:01", "01803301", "3275:0080"),
    ("G12A (S905X2)", "G12A", "X96Max_P (G12A, 4 GiB, external Ethernet PHY)",
     "02:00:00:00:00:02", "001cc916", "06b8:103b"),
    ("SM1 (S905X3)", "SM1", "X96Max_P (SM1, 4 GiB, external Ethernet PHY)",
     "02:00:00:00:00:03", "001cc916", "06b8:103b"),
)
SOC = "sys/devices/soc0/soc_id"
DT = "sys/firmware/devicetree/base"
MODEL = DT + "/model"
DT_ETH = DT + "/soc/ethernet@ff3f0000"
DT_MDIO = DT_ETH + "/mdio"
DT_MUX = DT + "/soc/bus@ff600000/mdio-multiplexer@4c000"
ETH = "sys/devices/platform/soc/ff3f0000.ethernet"
NET = ETH + "/net/eth0"
MUX = "sys/devices/platform/soc/ff600000.bus/ff64c000.mdio-multiplexer"
MDIO = "sys/bus/mdio_bus"
MDIO_CLASS = "sys/class/mdio_bus"
STMMAC = ETH + "/mdio_bus/stmmac-0"
INT_BUS = MUX + "/mdio_bus/mdio_mux-0.1"
EXT_BUS = MUX + "/mdio_bus/mdio_mux-0.0"
PHY = INT_BUS + "/mdio_mux-0.1:08"
DT_PHY = DT_MUX + "/mdio@1/ethernet-phy@8"
PHY_LINK = MDIO + "/devices/mdio_mux-0.1:08"
USB = "sys/bus/usb/devices"
HUB = "sys/devices/platform/xhci-hcd.0.auto/usb1"
TUNER = HUB + "/1-3"
INTERFACE = TUNER + "/1-3:1.0"


class Fixture:
    def __init__(self, root, unit):
        self.root = root
        raw_soc, soc, model, mac, phy_id, tuner = unit
        self.put(SOC, raw_soc + "\n")
        self.put(MODEL, model + "\0")
        self.put(NET + "/address", mac.upper() + "\n")
        internal = unit == UNITS[0]
        self.link("sys/class/net/eth0", NET)
        self.link(NET + "/device", ETH)
        self.link(ETH + "/of_node", DT_ETH)
        self.put(DT_ETH + "/compatible", "amlogic,meson-g12a-dwmac\0snps,dwmac-3.70a\0snps,dwmac\0")
        self.put(DT_ETH + "/status", "okay\0")
        self.put(DT_ETH + "/phy-mode", "rmii\0" if internal else "rgmii\0")
        self.cell(DT_ETH + "/phy-handle", 0x107 if internal else 0x108)
        self.put(DT_MDIO + "/compatible", "snps,dwmac-mdio\0")
        self.cell(DT_MDIO + "/phandle", 0x112)
        self.link(STMMAC + "/of_node", DT_MDIO)
        self.link(MDIO_CLASS + "/stmmac-0", STMMAC)
        self.put(DT_MUX + "/compatible", "amlogic,g12a-mdio-mux\0")
        self.cell(DT_MUX + "/mdio-parent-bus", 0x112)
        self.link(MUX + "/of_node", DT_MUX)
        # The internal mux branch exists on both variants, but only one PHY
        # is referenced by the Ethernet phy-handle. Never pick by ID alone.
        self.mdio(1, 8, "01803301", 0x107 if internal else None)
        if internal:
            self.cell(DT_MUX + "/mdio@0/reg", 0)
            self.put(DT_MUX + "/mdio@0/status", "disabled\0")
            self.phy = PHY
        else:
            self.phy = self.mdio(0, 0, phy_id, 0x108)
        # The positive internal fixture models a hardware-probed PHY; the
        # production DTS declares an ID, also inherited by the external units.
        internal_compatible = "ethernet-phy-ieee802.3-c22\0"
        if not internal:
            internal_compatible = "ethernet-phy-id0180.3301\0" + internal_compatible
        self.put(DT_PHY + "/compatible", internal_compatible)
        self.usb("usb1", HUB, "1d6b:0002")
        self.usb("1-3", TUNER, tuner)
        self.put(INTERFACE + "/uevent", "DEVTYPE=usb_interface\nINTERFACE=255/0/0\n")
        self.link(USB + "/1-3:1.0", INTERFACE)
        self.put("proc/17/mountinfo", RAM_ROOT + OTHER_MOUNTS)
        self.link("proc/self", "proc/17")
        self.put("proc/swaps", SWAP_HEADER)
        self.expected = dict(schema=1, root_fs="rootfs", swap_devices=[], soc=soc, model=model,
                             mac=mac, phy_id=phy_id, tuners=[tuner, "1d6b:0002"])

    def put(self, path, content):
        full = self.root / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(content if isinstance(content, bytes) else content.encode("ascii"))

    def link(self, path, target):
        full = self.root / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.symlink_to(os.path.relpath(self.root / target, full.parent))

    def cell(self, path, value):
        self.put(path, value.to_bytes(4, "big"))

    def mdio(self, branch, address, phy_id, phandle):
        bus = f"mdio_mux-0.{branch:x}"
        dev = f"{bus}:{address:02x}"
        path = f"{MUX}/mdio_bus/{bus}/{dev}"
        dt_branch = f"{DT_MUX}/mdio@{branch:x}"
        dt_phy = f"{dt_branch}/ethernet-phy@{address:x}"
        self.cell(dt_branch + "/reg", branch)
        self.cell(dt_phy + "/reg", address)
        if phandle is not None:
            self.cell(dt_phy + "/phandle", phandle)
        self.put(path + "/phy_id", "0x" + phy_id.upper() + "\n")
        self.link(MDIO_CLASS + "/" + bus, f"{MUX}/mdio_bus/{bus}")
        self.link(f"{MUX}/mdio_bus/{bus}/of_node", dt_branch)
        self.link(MDIO + "/devices/" + dev, path)
        self.link(path + "/of_node", dt_phy)
        self.link(path + "/subsystem", MDIO)
        return path

    def attach(self, *, reverse=True):
        self.link(NET + "/phydev", self.phy)
        if reverse:
            self.link(self.phy + "/attached_dev", NET)

    def replace_link(self, path, target):
        (self.root / path).unlink()
        self.link(path, target)

    def usb(self, name, path, identity):
        vendor, product = identity.upper().split(":")
        self.put(path + "/uevent", "DEVTYPE=usb_device\nDRIVER=usb\nTYPE=0/0/0\n")
        self.put(path + "/idVendor", vendor + "\n")
        self.put(path + "/idProduct", product + "\n")
        self.link(USB + "/" + name, path)

    def collect(self, **kwargs):
        return collect_board(self.root / "sys", self.root / "proc", **kwargs)


class LinuxBoardTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def fixture(self, unit=UNITS[0]):
        return Fixture(Path(tempfile.mkdtemp(dir=self.base)), unit)

    def test_all_three_fleet_board_shapes(self):
        for unit in UNITS:
            with self.subTest(model=unit[2]):
                fx = self.fixture(unit)
                self.assertEqual(fx.collect(), fx.expected)
                fx.attach()
                self.assertEqual(fx.collect(), fx.expected)

    def test_observes_without_matching_fleet_or_deduplicating_usb_ids(self):
        fx = self.fixture()
        fx.put(SOC, "SM1 (S905X3)\n")
        fx.usb("1-4", HUB + "/1-4", "3275:0080")
        fx.put(INTERFACE + "/idVendor", "06b8\n")
        fx.put(INTERFACE + "/idProduct", "103b\n")
        self.assertEqual(fx.collect(), {**fx.expected, "soc": "SM1",
                                       "tuners": ["3275:0080", "3275:0080", "1d6b:0002"]})

    def test_only_explicit_interface_and_optional_phy_backlink(self):
        fx = self.fixture()
        fx.attach(reverse=False)
        lan = ETH + "/net/lan0"
        (fx.root / NET).rename(fx.root / lan)
        (fx.root / "sys/class/net/eth0").unlink()
        fx.link("sys/class/net/lan0", lan)
        self.assertEqual(fx.collect(ethernet="lan0"), fx.expected)
        with self.assertRaises(ValueError):
            fx.collect()
        for invalid in ("", "../eth0", "/dev/eth0", "bad/eth0", "a" * 16, None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "interface name"):
                fx.collect(ethernet=invalid)

    def test_non_ram_or_ambiguous_root_is_not_normalized_to_rootfs(self):
        disk = "2 1 179:2 / / rw - ext4 /dev/mmcblk0p2 rw\n"
        for root in (disk, disk.replace("/dev/mmcblk0p2", "rootfs"),
                     RAM_ROOT.replace("- rootfs rootfs", "- tmpfs rootfs"),
                     RAM_ROOT.replace("- rootfs rootfs", "- ramfs rootfs"),
                     RAM_ROOT.replace("- rootfs rootfs", "- rootfs tmpfs"),
                     RAM_ROOT.replace(" / / ", " /subdir / "),
                     RAM_ROOT.replace(" / / ", " / /not-root "),
                     RAM_ROOT.replace("1 1 0:2", "1 1 179:2"),
                     RAM_ROOT.replace("1 1 0:2", "1 1 0:0"),
                     RAM_ROOT.replace("1 1 0:2", "1 2 0:2"),
                     RAM_ROOT + disk, RAM_ROOT + RAM_ROOT.replace("1 1", "2 2", 1),
                     RAM_ROOT + RAM_ROOT, RAM_ROOT + "unparseable\n", ""):
            with self.subTest(root=root):
                fx = self.fixture()
                fx.put("proc/17/mountinfo", root + OTHER_MOUNTS)
                with self.assertRaisesRegex(ValueError, "mountinfo"):
                    fx.collect()

    def test_swaps_must_be_a_well_formed_header_only(self):
        for swaps in ("", "Filename Type Size Used Priority", "Filename Type Size Used\n",
                      SWAP_HEADER + "/dev/mmcblk0p2 partition 8192 0 -2\n",
                      SWAP_HEADER + "/mnt/swapfile file 8192 1024 -1\n", SWAP_HEADER + "\n"):
            with self.subTest(swaps=swaps):
                fx = self.fixture()
                fx.put("proc/swaps", swaps)
                with self.assertRaisesRegex(ValueError, "swaps"):
                    fx.collect()

    def test_invalid_or_unsupported_sysfs_strings(self):
        expected_model = UNITS[0][2]
        for path, wrong in (
                (SOC, "G12A\n"), (SOC, "Unknown (Unknown)\n"), (SOC, "G12A (Unknown)\n"),
                (SOC, "G12A (S905X3)\n"), (SOC, "G12A (S905X2)\nSM1 (S905X3)\n"),
                (MODEL, expected_model), (MODEL, expected_model + "\0\0"),
                (MODEL, expected_model + "\0Other\0"), (MODEL, expected_model + "\0\n"),
                (MODEL, "\0"), (MODEL, b"\xff\0"), (MODEL, b"a" * 129 + b"\0"),
                (NET + "/address", "90:0E:B3:0E:17:1B\r\n"),
                (NET + "/address", "90:0e:b3:0e:17\n"),
                (PHY + "/phy_id", "01803301\n"), (PHY + "/phy_id", "0x1803301\n")):
            with self.subTest(path=path, wrong=wrong):
                fx = self.fixture()
                fx.put(path, wrong)
                with self.assertRaises(ValueError):
                    fx.collect()

    def test_missing_authoritative_paths_do_not_fall_back(self):
        for path in (SOC, MODEL, NET + "/address", NET + "/device", ETH + "/of_node",
                     DT_ETH + "/phy-mode", DT_ETH + "/phy-handle", DT_PHY + "/phandle",
                     DT_MUX + "/mdio-parent-bus", DT_MDIO + "/phandle", PHY_LINK, PHY + "/of_node",
                     PHY + "/phy_id", PHY + "/subsystem", INT_BUS + "/of_node", MUX + "/of_node",
                     MDIO_CLASS + "/mdio_mux-0.1", STMMAC + "/of_node", MDIO_CLASS + "/stmmac-0",
                     TUNER + "/uevent", TUNER + "/idProduct", "proc/17/mountinfo", "proc/swaps"):
            with self.subTest(path=path):
                fx = self.fixture()
                fx.attach()  # Even a valid attachment must not replace the missing authority.
                fx.put("proc/cmdline", "rdinit=/init x96.aml_dt=g12a_u212_2g\n")
                fx.put("sys/firmware/devicetree/base/compatible", "amlogic,g12a\0")
                (fx.root / path).unlink()
                with self.assertRaises(ValueError):
                    fx.collect()

    def test_usb_requires_unambiguous_devtype_and_valid_vidpid(self):
        for content in ("", "TYPE=0/0/0\n", "DEVTYPE=usb_unknown\n", "DEVTYPE=usb_device",
                        "DEVTYPE=usb_interface\nDEVTYPE=usb_device\n",
                        "DEVTYPE=usb_device\nDEVTYPE=usb_device\n",
                        "DEVTYPE=usb_device\nline-without-equals\n"):
            with self.subTest(content=content):
                fx = self.fixture()
                fx.put(TUNER + "/uevent", content)
                with self.assertRaisesRegex(ValueError, "USB uevent"):
                    fx.collect()
        for content in ("27\n", "008g\n", " 0080\n", "0080 \n", "0080\n0001\n"):
            with self.subTest(content=content):
                fx = self.fixture()
                fx.put(TUNER + "/idProduct", content)
                with self.assertRaisesRegex(ValueError, "idProduct"):
                    fx.collect()
        fx = self.fixture()
        fx.link(USB + "/1-4", TUNER)
        with self.assertRaisesRegex(ValueError, "duplicate route"):
            fx.collect()

    def test_phy_backlink_cannot_name_another_device(self):
        fx = self.fixture()
        fx.attach()
        fx.replace_link(PHY + "/attached_dev", HUB)
        with self.assertRaisesRegex(ValueError, "attached_dev"):
            fx.collect()

    def test_phy_handle_and_cells_are_unambiguous_and_big_endian(self):
        for path, content in (
                (DT_ETH + "/phy-handle", b"\x07\x01\x00\x00"),  # reversed endian
                (DT_ETH + "/phy-handle", b"\x00\x01\x07"),
                (DT_ETH + "/phy-handle", b"\x00\x00\x01\x07" * 2),
                (DT_ETH + "/phy-handle", b"\x00" * 4),
                (DT_ETH + "/phy-handle", b"\xff" * 4),
                (DT_PHY + "/linux,phandle", b"\x00\x00\x01\x08"),
                (DT + "/unrelated/phandle", b"\x00\x00\x01\x07"),
                (DT + "/unrelated/phandle", b"\x00\x00\x01\x12"),
                (DT_PHY + "/reg", b"\x00\x00\x00\x00"),
                (DT_MUX + "/mdio-parent-bus", b"\x00\x00\x01\x07"),
                (DT_ETH + "/phy-mode", "rgmii\0"), (DT_ETH + "/phy-mode", "rmii"),
                (DT_ETH + "/phy-mode", "rmii\0rgmii\0"),
                (DT_MUX + "/mdio@1/status", "disabled\0")):
            with self.subTest(path=path, content=content):
                fx = self.fixture()
                fx.put(path, content)
                with self.assertRaises(ValueError):
                    fx.collect()

    def test_registered_mdio_links_match_hardware_and_dt_topology(self):
        for path, target in (
                (NET + "/device", MUX), (ETH + "/of_node", DT_MUX),
                (STMMAC + "/of_node", DT_MUX + "/mdio@1"),
                (MDIO_CLASS + "/stmmac-0", INT_BUS),
                (MUX + "/of_node", DT_ETH),
                (INT_BUS + "/of_node", DT_MUX + "/mdio@0"),
                (MDIO_CLASS + "/mdio_mux-0.1", STMMAC),
                (PHY + "/subsystem", "sys/bus/usb"), (PHY + "/of_node", DT_MDIO)):
            with self.subTest(path=path, target=target):
                fx = self.fixture()
                fx.replace_link(path, target)
                with self.assertRaises(ValueError):
                    fx.collect()
        fx = self.fixture()
        fx.link(MDIO + "/devices/duplicate", PHY)
        with self.assertRaisesRegex(ValueError, "duplicate or mislabeled"):
            fx.collect()

    def test_wrong_or_duplicate_phy_is_not_equivalent_even_with_same_id(self):
        fx = self.fixture(UNITS[1])
        fx.put(PHY + "/phy_id", "0x001cc916\n")
        self.assertEqual(fx.collect(), fx.expected)  # unrelated PHY has the same ID
        fx.link(NET + "/phydev", PHY)
        with self.assertRaisesRegex(ValueError, "phydev"):
            fx.collect()
        (fx.root / NET / "phydev").unlink()
        fx.replace_link(PHY + "/of_node", DT_MUX + "/mdio@0/ethernet-phy@0")
        with self.assertRaisesRegex(ValueError, "one registered PHY"):
            fx.collect()

    def test_selected_phy_with_dt_declared_id_is_not_hardware_evidence(self):
        fixture = self.fixture()
        fixture.put(DT_PHY + "/compatible", "ethernet-phy-id0180.3301\0ethernet-phy-ieee802.3-c22\0")
        for attached in (False, True):
            with self.subTest(attached=attached):
                if attached:
                    fixture.attach()
                with self.assertRaisesRegex(ValueError, "DT-declared PHY ID"):
                    fixture.collect()
        # Conservatively reject a forced ID anywhere in the compatible list.
        fixture.put(DT_PHY + "/compatible", "ethernet-phy-ieee802.3-c22\0ethernet-phy-id0180.3301\0")
        with self.assertRaisesRegex(ValueError, "DT-declared PHY ID"):
            fixture.collect()

    def test_requires_and_reports_the_registered_mdio_phy_id(self):
        fx = self.fixture()
        fx.put(PHY + "/phy_id", "0x87654321\n")
        self.assertEqual(fx.collect(), {**fx.expected, "phy_id": "87654321"})
        (fx.root / PHY / "phy_id").unlink()
        with self.assertRaisesRegex(ValueError, "phy_id"):
            fx.collect()

    def test_mdio_phy_id_and_dt_properties_cannot_be_aliases(self):
        for path, aliased in ((PHY + "/phy_id", "0x01803301\n"),
                              (DT_PHY + "/phandle", b"\x00\x00\x01\x07")):
            with self.subTest(path=path):
                fx = self.fixture()
                fx.put(path + "-other", aliased)
                fx.replace_link(path, path + "-other")
                with self.assertRaisesRegex(ValueError, "direct attribute"):
                    fx.collect()

    def test_phydev_if_present_must_be_a_live_link(self):
        fx = self.fixture()
        fx.link(NET + "/phydev", PHY + "-missing")
        with self.assertRaisesRegex(ValueError, "phydev"):
            fx.collect()
        (fx.root / NET / "phydev").unlink()
        (fx.root / NET / "phydev").mkdir()
        with self.assertRaisesRegex(ValueError, "phydev"):
            fx.collect()

    def test_reads_are_bounded_and_accept_only_regular_files(self):
        for path, limit in ((SOC, 4096), ("proc/17/mountinfo", 1024 * 1024),
                            ("proc/swaps", 4096), (TUNER + "/uevent", 4096)):
            with self.subTest(path=path):
                fx = self.fixture()
                fx.put(path, b" " * (limit + 1))
                with self.assertRaisesRegex(ValueError, "oversized"):
                    fx.collect()
        fx = self.fixture()
        (fx.root / MODEL).unlink()
        os.mkfifo(fx.root / MODEL)
        with self.assertRaisesRegex(ValueError, "regular observation file"):
            fx.collect()

    def test_symlinks_must_resolve_within_their_tree_and_physical_route(self):
        for path in (SOC, MODEL, "sys/class/net/eth0", NET + "/address", NET + "/phydev",
                     NET + "/device", ETH + "/of_node", PHY_LINK, PHY + "/of_node",
                     PHY + "/phy_id", USB + "/1-3", TUNER + "/idVendor",
                     "proc/swaps", "proc/self", "proc/17/mountinfo"):
            with self.subTest(path=path):
                fx = self.fixture()
                other = self.fixture()
                fx.attach()
                other.attach()
                (fx.root / path).unlink()
                (fx.root / path).symlink_to((other.root / path).resolve(strict=True))
                with self.assertRaisesRegex(ValueError, "escaping path"):
                    fx.collect()
        for path in ("sys/class/net/eth0", NET + "/phydev", USB + "/1-3"):
            with self.subTest(path=path):
                fx = self.fixture()
                fx.attach()
                fx.replace_link(path, "sys/bus/usb")
                with self.assertRaisesRegex(ValueError, "below devices"):
                    fx.collect()
        fx = self.fixture()
        (fx.root / NET / "address").unlink()
        fx.put(HUB + "/address", UNITS[0][3] + "\n")
        fx.link(NET + "/address", HUB + "/address")
        with self.assertRaisesRegex(ValueError, "resolved path must be below"):
            fx.collect()

    def test_symlink_loop_fails(self):
        fx = self.fixture()
        (fx.root / "proc/self").unlink()
        fx.link("proc/self", "proc/self")
        with self.assertRaises(ValueError):
            fx.collect()


if __name__ == "__main__":
    unittest.main()

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from x96_fleet import get_unit, load_fleet, validate_fleet


class FleetInventory(unittest.TestCase):
    def setUp(self):
        self.fleet = load_fleet()

    def test_distinguishes_unit3_chip_from_its_serial_prompt(self):
        unit = get_unit(self.fleet, "unit3")
        self.assertEqual(unit["aml_dt"], "sm1_ac213_4g")
        self.assertEqual(self.fleet["boards"][unit["board"]]["vdec"], "amlogic,sm1-vdec")

    def test_unit_id_is_never_inferred(self):
        for value in (None, "", 1, "3", "unit0", "../unit1", "unit999"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                get_unit(self.fleet, value)

    def test_fourth_unit_is_an_inventory_change_not_a_second_board_definition(self):
        fourth = copy.deepcopy(self.fleet["units"]["unit1"])
        fourth.update(ipv4="192.0.2.120", hostname="x96max-p4", mac="02:00:00:00:00:04",
                      host_key="SHA256:" + "x" * 43)
        fourth["media"]["cid"] = "4" * 32
        self.fleet["units"]["unit4"] = fourth
        self.assertEqual(get_unit(validate_fleet(self.fleet), "unit4")["board"], fourth["board"])

    def test_missing_unknown_and_duplicate_identity_stop_the_entire_inventory(self):
        for attr, value in (("host_key", self.fleet["units"]["unit1"]["host_key"]),
                            ("mac", self.fleet["units"]["unit1"]["mac"]),
                            ("ipv4", "192.0.2.80"), ("service", "unknown"),
                            ("media", self.fleet["units"]["unit1"]["media"]),
                            ("aml_dt", "")):
            with self.subTest(attr=attr), self.assertRaises(ValueError):
                candidate = copy.deepcopy(self.fleet)
                candidate["units"]["unit3"][attr] = value
                validate_fleet(candidate)
        self.fleet["units"]["unit2"]["media"].pop("serial")
        with self.assertRaises(ValueError):
            validate_fleet(self.fleet)

    def test_duplicate_json_key_is_an_error_not_a_last_value_wins_override(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fleet.json"
            path.write_text(json.dumps(self.fleet).replace('"schema": 1', '"schema": 1, "schema": 1'))
            with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                load_fleet(path)

    def test_usb_identity_must_not_be_applied_to_an_sd_boot_board(self):
        self.fleet["units"]["unit2"]["board"] = self.fleet["units"]["unit3"]["board"]
        with self.assertRaisesRegex(ValueError, "transport and registered media differ"):
            validate_fleet(self.fleet)


if __name__ == "__main__":
    unittest.main()

import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import x96_lab_fleet
from x96_fleet import load_fleet
from x96_spare_registration import verify_spare_registration


def sha(data):
    return hashlib.sha256(data).hexdigest()


class VerifyLabFleet(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.release = "lab-fixture"
        self.root = self.work / self.release
        self.root.mkdir()
        self.fleet = load_fleet()
        self.record = {"schema": 1, "release": self.release, "os_id": sha(b"fixture OS"),
                       "deployable": False, "units": {}}
        self.record_path = self.root / "release-record.json"
        self.sums = {name: sha(name.encode()) for name in ("Image", "rootfs.cpio.uboot", "rootfs.cpio.gz")}
        self.dtb_names = {}
        self.images = {}
        self.evidence = {}
        spare_media = {}
        for i, (uid, unit) in enumerate(self.fleet["units"].items(), 1):
            dtb = self.fleet["boards"][unit["board"]]["dtb"]
            self.dtb_names[uid] = dtb
            self.sums[dtb] = sha(dtb.encode())
            image = self.root / uid / f"x96max-{uid}-{self.release}.img"
            image.parent.mkdir()
            image.write_bytes(uid.encode() * 128)
            self.images[uid] = image
            pins = {"image_sha256": sha(image.read_bytes()), "manifest_sha256": sha(f"{uid} manifest".encode())}
            self.record["units"][uid] = pins
            self.evidence[uid] = {"unit": uid, "release": self.release, "os_id": self.record["os_id"],
                                  "deployable": False, "write_authorized": False, **pins,
                                  "files": {role: {"sha256": self.sums[name]}
                                            for role, name in (("kernel", "Image"), ("rootfs", "rootfs.cpio.uboot"),
                                                               ("dtb", dtb))}}
            spare = dict(unit["media"], fat_id=f"F1F1-{i:04X}", partition=1)
            if spare["kind"] == "sd":
                spare["cid"] = f"{240 + i:032x}"
            else:
                spare.update(usb_id="cafe:1234", serial=f"fictional-spare-{i}")
            spare_media[uid] = spare
        self.registration = json.dumps({"schema": 1, "release": self.release, "units": spare_media}).encode()
        self.spare_args = {"registration": self.registration, "registration_sha256": sha(self.registration)}
        self.write_record()
        self.inventory = self.enterContext(patch.object(x96_lab_fleet, "verify_inventory_lab",
                                                        side_effect=self.checked_evidence))
        self.spare = self.enterContext(patch.object(x96_lab_fleet, "verify_spare_lab",
                                                    side_effect=self.spare_evidence))

    def write_record(self, record=None):
        raw = json.dumps(self.record if record is None else record, sort_keys=True).encode()
        self.record_path.write_bytes(raw)
        self.record_pin = sha(raw)

    def common_args(self):
        raw = "".join(f"{digest}  {name}\n" for name, digest in sorted(self.sums.items())).encode()
        return {"common_sums": raw, "common_sums_sha256": sha(raw)}

    def write_spare_record(self, **overrides):
        pins = {"common_sums_sha256": self.common_args()["common_sums_sha256"],
                "spare_registration_sha256": self.spare_args["registration_sha256"]}
        pins.update(overrides)
        self.write_record({**self.record, **pins})

    def checked_evidence(self, fleet, uid, release, image, image_sha, manifest_sha, **common):
        self.assertEqual(fleet, self.fleet)
        self.assertEqual(release, self.release)
        self.assertEqual(image, self.images[uid])
        self.assertEqual({"image_sha256": image_sha, "manifest_sha256": manifest_sha}, self.record["units"][uid])
        self.assertEqual(common, self.common_args())
        return copy.deepcopy(self.evidence[uid])

    def spare_evidence(self, *args, registration, registration_sha256, **common):
        # Keep the real registration check; replace only the image evidence.
        verify_spare_registration(args[0], args[2], registration, registration_sha256=registration_sha256)
        self.assertEqual({"registration": registration, "registration_sha256": registration_sha256}, self.spare_args)
        return {**self.checked_evidence(*args, **common), "spare_registration_sha256": registration_sha256,
                "common_sums_sha256": common["common_sums_sha256"]}

    def verify(self, *, root=None, **overrides):
        args = {"record_sha256": self.record_pin, **self.common_args(), **overrides}
        return x96_lab_fleet.verify_lab_fleet(self.fleet, self.release, self.root if root is None else root, **args)

    def reject_before_images(self, **overrides):
        with self.assertRaises(ValueError):
            self.verify(**overrides)
        self.inventory.assert_not_called()
        self.spare.assert_not_called()

    def assert_fleet_evidence(self, result, selected):
        self.assertIs(result["deployable"], False)
        self.assertIs(result["write_authorized"], False)
        self.assertEqual(set(result["units"]), {"unit1", "unit2", "unit3"})
        self.assertCountEqual([invocation.args[1] for invocation in selected.call_args_list], result["units"])

    def test_inventory_record_dispatches_all_units_with_their_own_pins(self):
        self.assert_fleet_evidence(self.verify(), self.inventory)
        self.spare.assert_not_called()

    def test_spare_record_dispatches_all_units_with_independent_spare_and_common_pins(self):
        self.write_spare_record()
        self.assert_fleet_evidence(self.verify(**self.spare_args), self.spare)
        self.inventory.assert_not_called()

    def test_wrong_record_or_common_pin_is_rejected_before_image_checks(self):
        for field in ("record_sha256", "common_sums_sha256"):
            with self.subTest(field=field):
                self.reject_before_images(**{field: "0" * 64})
        # Semantically the same record is still a different pinned byte string.
        self.record_path.write_bytes(self.record_path.read_bytes() + b"\n")
        self.reject_before_images()

    def test_spare_profile_cannot_be_selected_or_bypassed_by_the_caller(self):
        self.reject_before_images(**self.spare_args)  # Inventory record with spare arguments.
        self.write_spare_record()
        self.reject_before_images()  # Spare record without independent spare arguments.
        for field in self.spare_args:
            with self.subTest(omitted=field):
                self.reject_before_images(**{k: v for k, v in self.spare_args.items() if k != field})

    def test_spare_registration_bytes_must_match_the_independent_pin(self):
        self.write_spare_record()
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.verify(**{**self.spare_args, "registration": self.registration + b"\n"})
        self.inventory.assert_not_called()

    def test_spare_record_bindings_must_match_independent_pins(self):
        for field in ("spare_registration_sha256", "common_sums_sha256"):
            with self.subTest(record_field=field):
                self.write_spare_record(**{field: "0" * 64})
                self.reject_before_images(**self.spare_args)

    def test_record_requires_the_exact_fleet_unit_set_and_valid_unit_pins(self):
        rows = self.record["units"]
        missing = {uid: row for uid, row in rows.items() if uid != "unit3"}
        extra = {**rows, "unit4": rows["unit3"]}
        invalid = {**rows, "unit3": {**rows["unit3"], "manifest_sha256": "wrong-length"}}
        for case, units in (("missing", missing), ("extra", extra), ("invalid pin", invalid)):
            with self.subTest(case=case):
                self.write_record({**self.record, "units": units})
                self.reject_before_images()

    def test_record_schema_release_and_deployable_are_strict(self):
        for field, value in (("schema", True), ("release", "other-release"), ("deployable", True), ("deployable", 0)):
            with self.subTest(field=field, value=value):
                self.write_record({**self.record, field: value})
                self.reject_before_images()

    def test_common_sums_require_every_unit_dtb(self):
        self.sums.pop(self.dtb_names["unit3"])
        with self.assertRaises(ValueError):
            self.verify()

    def test_per_unit_evidence_must_bind_unit_release_and_record_os(self):
        result = self.evidence["unit3"]
        for field, value in (("unit", "unit2"), ("release", "other-release"), ("os_id", sha(b"other OS")),
                             ("deployable", True), ("write_authorized", True)):
            with self.subTest(field=field), patch.dict(result, {field: value}), self.assertRaises(ValueError):
                self.verify()

    def test_evidence_content_must_match_the_pinned_kernel_rootfs_and_selected_dtb(self):
        files = self.evidence["unit3"]["files"]
        for role, digest in (("kernel", sha(b"other kernel")), ("rootfs", sha(b"other rootfs")),
                             ("dtb", self.sums[self.dtb_names["unit2"]])):
            with self.subTest(role=role), patch.dict(files[role], {"sha256": digest}), self.assertRaises(ValueError):
                self.verify()

    def test_matching_pins_do_not_make_duplicate_dtbs_distinct(self):
        duplicate = self.sums[self.dtb_names["unit2"]]
        self.sums[self.dtb_names["unit3"]] = duplicate
        self.evidence["unit3"]["files"]["dtb"]["sha256"] = duplicate
        with self.assertRaises(ValueError):
            self.verify()

    def test_release_root_must_be_a_real_directory(self):
        linked_root = self.work / "linked-release"
        linked_root.symlink_to(self.root, target_is_directory=True)
        for root in (linked_root, self.record_path, self.work / "missing"):
            with self.subTest(root=root.name):
                self.reject_before_images(root=root)

    def test_rejects_symlinked_release_record_even_if_its_bytes_match(self):
        external = self.work / "outside-record.json"
        self.record_path.rename(external)
        self.record_path.symlink_to(external)
        self.reject_before_images()

    def test_rejects_symlinked_unit_directory(self):
        directory = self.images["unit3"].parent
        external = self.work / "outside-unit"
        directory.rename(external)
        directory.symlink_to(external, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.verify()

    def test_rejects_symlinked_image_even_if_its_bytes_match(self):
        image = self.images["unit3"]
        external = self.work / "outside.img"
        image.rename(external)
        image.symlink_to(external)
        with self.assertRaises(ValueError):
            self.verify()
        self.assertNotIn("unit3", [invocation.args[1] for invocation in self.inventory.call_args_list])

    def test_rejects_missing_canonical_image_even_if_another_img_exists(self):
        image = self.images["unit3"]
        image.rename(image.with_name(image.name.replace("unit3", "unit2")))
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.verify()
        self.inventory.assert_not_called()
        self.spare.assert_not_called()


if __name__ == "__main__":
    unittest.main()

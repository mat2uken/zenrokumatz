import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
BOARD = Path("board/x96max")
ENTRY = Path("scripts/build-common-in-container.sh")
OS_ID = "1a" * 32
EXTRA_DTB = "meson-x96-registered-board.dtb"
FALLBACKS = ("sbin/init", "etc/init", "bin/init", "bin/sh", "usr/sbin/init", "usr/bin/init", "usr/bin/sh")
SECRETS = ("etc/hostname", "etc/network/interfaces", "etc/network/wait-carrier",
           "etc/default/pix-stream-linux", "etc/default/bcas-linux",
           "etc/bcas/tokens", "etc/bcas/cardrelay.conf", "etc/ssh/ssh_host_ed25519_key",
           "etc/dropbear/dropbear_ed25519_host_key", "root/.ssh/authorized_keys",
           "etc/default/dropbear")

MERGE = r"""
import re
from pathlib import Path
import sys

assert sys.argv[1] == "-m"
config = {}
for item in sys.argv[2:]:
    for line in Path(item).read_text().splitlines():
        if match := re.fullmatch(r"(# )?(BR2_[A-Z_a-z0-9]+)(=.*| is not set)", line):
            config[match[2]] = line
Path(sys.argv[2]).write_text("\n".join(config.values()) + "\n")
"""

MAKE = r"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

with open(os.environ["MOCK_LOG"], "a") as log:
    print(json.dumps(["make", *sys.argv[1:]]), file=log)
vars = dict(arg.split("=", 1) for arg in sys.argv[1:] if "=" in arg)
project, out, dl = map(Path, (vars["BR2_EXTERNAL"], vars["O"], vars["BR2_DL_DIR"]))
assert vars["LINUX_DTS_LIST"] == "" and vars["LINUX_DTSO_LIST"] == ""
config = out / ".config"
goal = sys.argv[-1]
if goal == "x96max_defconfig":
    shutil.copyfile(project / "configs/x96max_defconfig", config)
    sys.exit()
opts = dict(line.split("=", 1) for line in config.read_text().splitlines() if line.startswith("BR2_") and "=" in line)
if goal == "olddefconfig":
    with config.open("a") as f:
        print("BR2_LINUX_KERNEL_VERSION=" + opts["BR2_LINUX_KERNEL_CUSTOM_VERSION_VALUE"], file=f)
    if os.environ.get("MOCK_UNSAFE"):
        config.write_text(config.read_text().replace('BR2_ROOTFS_POST_IMAGE_SCRIPT=""',
                                                     'BR2_ROOTFS_POST_IMAGE_SCRIPT="old.sh"'))
    sys.exit()
assert goal == "rootfs-cpio"

version = opts["BR2_LINUX_KERNEL_VERSION"].strip('"')
assert (dl / "linux" / f"linux-{version}.tar.xz").is_file()
kernel = out / "build" / f"linux-{version}"
kernel.mkdir(parents=True)
fragments = opts["BR2_LINUX_KERNEL_CONFIG_FRAGMENT_FILES"].strip('"').split()
actual = "".join(Path(p).read_text() for p in fragments) + "CONFIG_FAT_FS=y\n"
dropped = os.environ.get("MOCK_MODULE")
if dropped:
    actual = actual.replace(f"{dropped}=y\n", f"{dropped}=m\n")
default_init = "/usr/bin/other-init" if os.environ.get("MOCK_DEFAULT_INIT") else ""
actual += f'CONFIG_DEFAULT_INIT="{default_init}"\n'
(kernel / ".config").write_text(actual)

overlay = Path(opts["BR2_ROOTFS_OVERLAY"].strip('"'))
assert sorted(str(p.relative_to(overlay)) for p in overlay.rglob("*") if p.is_file()) == [
    "etc/modules-load.d/neutral.conf", "lib/firmware/neutral.bin"]
build_dir = out / "build"
stage = build_dir / "buildroot-fs/cpio/target"
shutil.copytree(overlay, stage)
busybox = stage / "bin/busybox"
busybox.parent.mkdir()
busybox.write_text("mock BusyBox")
busybox.chmod(0o755)
finalize = opts["BR2_ROOTFS_POST_FAKEROOT_SCRIPT"].strip('"').replace(
    "$(BR2_EXTERNAL_X96MAX_PATH)", str(project))
subprocess.run([finalize, str(stage), opts["BR2_ROOTFS_POST_FAKEROOT_SCRIPT_ARGS"].strip('"')],
               check=True, env={**os.environ, "BUILD_DIR": str(build_dir)})

images = out / "images"
images.mkdir()
names = ["Image", "rootfs.cpio.gz", "rootfs.cpio.uboot", "meson-diagnostic.dtb"]
names += [Path(n).name + ".dtb" for n in opts["BR2_LINUX_KERNEL_INTREE_DTS_NAME"].strip('"').split()]
for name in names:
    if name != os.environ.get("MOCK_MISSING_ARTIFACT"):
        (images / name).write_text("mock " + name)
cc = out / "host/bin/aarch64-buildroot-linux-gnu-gcc"
cc.parent.mkdir(parents=True)
cc.write_text("#!/bin/sh\necho mock-toolchain\n")
cc.chmod(0o755)
"""

CURL = """
import json
import os
from pathlib import Path
import shutil
import sys
from urllib.parse import urlsplit

args = sys.argv[1:]
url = args[-1]
with open(os.environ["MOCK_LOG"], "a") as log:
    print(json.dumps(["curl", url]), file=log)
archive = Path(os.environ["MOCK_DOWNLOADS"]) / Path(urlsplit(url).path).name
shutil.copyfile(archive, args[args.index("--output") + 1])
"""


@unittest.skipUnless(shutil.which("sha256sum") and shutil.which("tar"), "needs sha256sum and tar")
class CommonBuildTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="x96common-")
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.project = self.tmp / "repo"
        self.board = self.project / BOARD
        self.build = self.tmp / "build"
        self.export = self.tmp / "export"
        self.downloads = self.tmp / "downloads"
        self.tools = self.tmp / "bin"
        self.log = self.tmp / "log"
        for directory in (self.build, self.export, self.downloads, self.tools):
            directory.mkdir()
        for path in (ENTRY, Path("configs/x96max_defconfig"), BOARD / "linux.fragment",
                     BOARD / "ramboot-common.fragment", BOARD / "common-rootfs-finalize.sh",
                     BOARD / "common-stop-init"):
            destination = self.project / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / path, destination)
        for path in ("vendor/siano-userland/siano-ts.c", "vendor/meson-sm1-codecs/Makefile",
                     "vendor/meson-sm1-codecs/venc-h264/venc.c", "vendor/pix-userland/Makefile",
                     "vendor/pix-userland/firmware/dt295.bin", "scripts/apply-vendor-patches.sh",
                     "vendor/torne/third_party/arib25/arib_std_b25.c"):
            self.write(self.project / path, "fixture")
        fleet = json.loads((REPO / BOARD / "fleet.json").read_text())
        fleet["boards"]["new-board-without-unit"] = {"dtb": EXTRA_DTB}
        self.write(self.board / "fleet.json", json.dumps(fleet))
        self.dtbs = sorted({board["dtb"] for board in fleet["boards"].values()})
        for dtb in self.dtbs + ["meson-diagnostic.dtb"]:
            self.write(self.board / "dts/amlogic" / dtb.replace(".dtb", ".dts"), "mock")
        for path in [*SECRETS, "etc/init.d/S97pix-stream", "usr/bin/pix-stream-linux",
                     "lib/firmware/neutral.bin", "etc/modules-load.d/neutral.conf"]:
            self.write(self.board / "overlay" / path, "fixture")
        self.write(self.build / "output/.config", "existing O= sentinel")

        self.mock_python(self.tools / "make", MAKE)
        self.mock_python(self.tools / "curl", CURL)
        self.write(self.tools / "chown", "#!/bin/sh\n[ \"$1\" = 0:0 ]\n").chmod(0o755)
        self.versions = {"buildroot": "2100.01.3", "linux": "7.20.55"}
        src = self.tmp / f"buildroot-{self.versions['buildroot']}"
        self.mock_python(src / "support/kconfig/merge_config.sh", MERGE)
        with tarfile.open(self.downloads / f"{src.name}.tar.xz", "w:xz") as archive:
            archive.add(src, arcname=src.name)
        self.write(self.downloads / f"linux-{self.versions['linux']}.tar.xz", "fake linux tar")
        self.pins = {}
        for name, version in self.versions.items():
            filename = f"{name}-{version}.tar.xz"
            self.pins[name] = {"version": version, "url": f"https://fixture.invalid/pinned/{filename}",
                               "sha256": self.sha(self.downloads / filename)}
        self.write(self.project / "sources.lock.json", json.dumps(self.pins))

        self.env = {**os.environ, "PATH": str(self.tools) + os.pathsep + os.environ["PATH"],
                    "X96_COMMON_BUILD_DIR": str(self.build), "X96_COMMON_EXPORT_DIR": str(self.export),
                    "X96_COMMON_SOURCE_CACHE": "",
                    "MOCK_LOG": str(self.log), "MOCK_DOWNLOADS": str(self.downloads),
                    "X96MAX_PROFILE": "disk", "X96MAX_UNIT": "3", "JOBS": "2"}

    @staticmethod
    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        return path

    def mock_python(self, path, payload):
        self.write(path, f"#!{sys.executable}\n" + payload).chmod(0o755)

    def run_build(self, *args, **extra_env):
        return subprocess.run(["bash", str(self.project / ENTRY), *args],
                              env={**self.env, **extra_env}, capture_output=True, text=True, timeout=15)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_candidate_exports_all_and_only_fleet_artifacts_from_fresh_attempts(self):
        other_export = self.tmp / "export2"
        other_export.mkdir()
        for export in (self.export, other_export):
            result = self.run_build(OS_ID, X96_COMMON_EXPORT_DIR=str(export))
            self.assertEqual(result.returncode, 0, result.stderr)
            files = {"Image", *self.dtbs, "rootfs.cpio.gz", "rootfs.cpio.uboot",
                     "buildroot.config", "linux.config", "toolchain.txt"}
            sums = {name: sha for sha, name in (line.split("  ", 1) for line in
                    (export / "SHA256SUMS").read_text().splitlines())}
            self.assertEqual(sums, {name: self.sha(export / name) for name in files})
            self.assertEqual({item.name for item in export.iterdir()}, files | {"SHA256SUMS"})
            self.assertIn("CONFIG_USB_STORAGE=y", (export / "linux.config").read_text())
        calls = self.calls()
        self.assertEqual([call[1] for call in calls if call[0] == "curl"],
                         [pin["url"] for pin in self.pins.values()] * 2)
        makes = [call for call in calls if call[0] == "make"]
        self.assertEqual([m[-1] for m in makes], ["x96max_defconfig", "olddefconfig", "rootfs-cpio"] * 2)
        outputs = {Path(next(arg[2:] for arg in m if arg.startswith("O="))) for m in makes}
        self.assertEqual(len(outputs), 2)
        for output in outputs:
            self.assertEqual(output.parent.parent, self.build)
            stage = output / "build/buildroot-fs/cpio/target"
            self.assertEqual((stage / "etc/x96/os-id").read_bytes(), (OS_ID + "\n").encode())
            self.assertEqual((stage / "init").read_bytes(), (self.board / "common-stop-init").read_bytes())
        self.assertEqual((self.build / "output/.config").read_text(), "existing O= sentinel")

    def test_missing_local_project_source_never_reaches_compilation(self):
        source = self.project / "vendor/siano-userland/siano-ts.c"
        source.unlink()
        result = self.run_build(OS_ID)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("selected local package source missing: vendor/siano-userland/siano-ts.c", result.stderr)
        self.assertFalse(any(call[-1] == "rootfs-cpio" for call in self.calls()))
        self.assertFalse(list(self.export.iterdir()))

    def offline_cache(self):
        seed = self.tmp / "source-cache"
        (seed / "dl/linux").mkdir(parents=True)
        for name, version in self.versions.items():
            src = self.downloads / f"{name}-{version}.tar.xz"
            dest = seed if name == "buildroot" else seed / "dl/linux"
            shutil.copyfile(src, dest / src.name)
        return seed

    def test_offline_cache_import_is_isolated_and_does_not_curl(self):
        seed = self.offline_cache()
        self.write(seed / "dl/example/example-1.0.tar.gz", "seed archive")
        result = self.run_build(OS_ID, X96_COMMON_SOURCE_CACHE=str(seed))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.export / "SHA256SUMS").is_file())
        self.assertTrue(all(c[0] == "make" for c in self.calls()))
        imported, = self.build.glob("x96-common.*/dl/example/example-1.0.tar.gz")
        imported.write_text("processed copy")
        self.assertEqual((seed / "dl/example/example-1.0.tar.gz").read_text(), "seed archive")

    def test_bad_cached_pin_or_symlink_or_missing_source_prevents_build(self):
        seed = self.offline_cache()
        linux = seed / "dl/linux" / f'linux-{self.versions["linux"]}.tar.xz'
        linux.write_bytes(b"bad pin")
        result = self.run_build(OS_ID, X96_COMMON_SOURCE_CACHE=str(seed))
        self.assertIn("Linux SHA-256 mismatch", result.stderr)
        linux.unlink()
        result = self.run_build(OS_ID, X96_COMMON_SOURCE_CACHE=str(seed))
        self.assertIn("missing cached Linux archive", result.stderr)
        linux.symlink_to(self.downloads / linux.name)
        result = self.run_build(OS_ID, X96_COMMON_SOURCE_CACHE=str(seed))
        self.assertIn("invalid source cache archive", result.stderr)
        linux.unlink()
        shutil.copyfile(self.downloads / linux.name, linux)
        self.write(seed / "dl/unexpected/rootfs.cpio.gz", "not a package source")
        result = self.run_build(OS_ID, X96_COMMON_SOURCE_CACHE=str(seed))
        self.assertIn("invalid source cache archive", result.stderr)
        self.assertFalse(self.calls())
        self.assertFalse(list(self.export.iterdir()))

    def test_both_source_pins_are_checked_before_extraction_and_make(self):
        for name, version in self.versions.items():
            with self.subTest(source=name):
                archive = self.downloads / f"{name}-{version}.tar.xz"
                original = archive.read_bytes()
                archive.write_bytes(b"wrong archive")
                result = self.run_build(OS_ID)
                archive.write_bytes(original)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("SHA-256 mismatch", result.stderr)
                self.assertFalse(list(self.build.glob("x96-common.*/buildroot-*/")))
                self.assertTrue(all(call[0] == "curl" for call in self.calls()))
                self.assertFalse(list(self.export.iterdir()))

    def test_invalid_os_id_or_nonempty_export_or_lock_refuses_before_tools(self):
        for args in ((), ("unit1",), ("A" * 64,), (OS_ID, "all")):
            self.assertIn("expected one", self.run_build(*args).stderr)
        for parent in (self.build, self.export):
            lock = parent / ".x96-common.lock"
            lock.mkdir()
            self.assertIn("is locked", self.run_build(OS_ID).stderr)
            self.assertTrue(lock.is_dir())
            lock.rmdir()
        existing = self.write(self.export / ".old-data", "do not overwrite")
        self.assertIn("not empty", self.run_build(OS_ID).stderr)
        self.assertEqual(existing.read_text(), "do not overwrite")
        self.assertFalse(self.calls())

    def test_drift_or_missing_artifact_does_not_publish(self):
        for env, detail in [({"MOCK_UNSAFE": "yes"}, "POST_IMAGE_SCRIPT"),
                            ({"MOCK_MODULE": "CONFIG_USB_STORAGE"}, "CONFIG_USB_STORAGE=y"),
                            ({"MOCK_DEFAULT_INIT": "yes"}, "CONFIG_DEFAULT_INIT"),
                            ({"MOCK_MISSING_ARTIFACT": EXTRA_DTB}, EXTRA_DTB)]:
            with self.subTest(env=env):
                result = self.run_build(OS_ID, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(detail, result.stderr)
                self.assertFalse(list(self.export.iterdir()))

    def finalize(self, root, build_dir, os_id=OS_ID):
        return subprocess.run(["sh", str(self.board / "common-rootfs-finalize.sh"), str(root), os_id],
                              env={**self.env, "BUILD_DIR": str(build_dir)},
                              capture_output=True, text=True, timeout=5)

    def test_finalize_excludes_credentials_only_in_cpio_tree(self):
        build_dir = self.tmp / "build-output/build"
        stage = build_dir / "buildroot-fs/cpio/target"
        shared = build_dir.parent / "target"
        for root in (stage, shared):
            self.write(root / "bin/busybox", "fixture").chmod(0o755)
            for path in SECRETS + FALLBACKS + ("etc/inittab", "etc/init.d/rcS", "etc/issue"):
                self.write(root / path, "fixture")
        self.assertNotEqual(self.finalize(shared, build_dir).returncode, 0)
        self.assertNotEqual(self.finalize(stage, build_dir, "F" * 64).returncode, 0)
        self.assertTrue((stage / "etc/bcas/tokens").exists())
        outside = self.write(self.tmp / "outside", "untouched")
        (stage / "init").symlink_to(outside)
        result = self.finalize(stage, build_dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in SECRETS + FALLBACKS + ("etc/inittab", "etc/init.d/rcS"):
            self.assertFalse(os.path.lexists(stage / path), path)
            self.assertTrue((shared / path).is_file(), path)
        self.assertEqual(outside.read_text(), "untouched")
        self.assertTrue((stage / "etc/issue").is_file())
        self.assertEqual(stat.S_IMODE((stage / "init").lstat().st_mode), 0o755)
        marker = stage / "etc/x96/os-id"
        self.assertTrue(stat.S_ISREG(marker.lstat().st_mode))
        self.assertEqual(marker.read_bytes(), (OS_ID + "\n").encode())

    def test_finalize_rejects_missing_interpreter(self):
        build_dir = self.tmp / "build-output/build"
        stage = build_dir / "buildroot-fs/cpio/target"
        stage.mkdir(parents=True)
        self.assertIn("missing executable /bin/busybox", self.finalize(stage, build_dir).stderr)
        self.assertFalse((stage / "init").exists())

    def test_finalize_rejects_symlinked_staging_ancestors(self):
        build_dir = self.tmp / "build-output/build"
        stage = build_dir / "buildroot-fs/cpio/target"
        stage.mkdir(parents=True)
        sentinel = self.write(self.tmp / "foreign/network/interfaces", "untouched")
        (stage / "etc").symlink_to(sentinel.parent.parent, target_is_directory=True)
        self.assertIn("invalid staging directory", self.finalize(stage, build_dir).stderr)
        self.assertEqual(sentinel.read_text(), "untouched")


if __name__ == "__main__":
    unittest.main()

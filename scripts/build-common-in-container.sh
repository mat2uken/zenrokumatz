#!/bin/bash
# In-container common RAM-root candidate builder. It never builds a FAT image
# or takes /identity, a unit, or make targets. Run as the Buildroot builder:
#   bash /project/scripts/build-common-in-container.sh <64-hex-os-id>
# Requires writable /build and empty /export (both must already exist). Tests
# can override them with X96_COMMON_BUILD_DIR and X96_COMMON_EXPORT_DIR.
# X96_COMMON_SOURCE_CACHE may point to an isolated read-only public source
# cache (Buildroot tarball + dl/<package>/<archive>). Use a network-disabled
# container to prevent Buildroot fetching any uncached dependency.
# Each new attempt is retained for diagnosis. A successful flat export has
# SHA256SUMS as its final member; unpackaged candidates are not deployable.
set -euo pipefail
fail() { echo "build-common: $*" >&2; exit 1; }
export LC_ALL=C
unset CDPATH MAKEFLAGS MFLAGS GNUMAKEFLAGS MAKEOVERRIDES MAKEFILES KCONFIG_CONFIG BR2_CONFIG
# Use the declared builder image tools in the normal entry; only isolated fixture
# invocations with explicit roots use the caller's test shims.
if [[ -z ${X96_COMMON_BUILD_DIR:-} && -z ${X96_COMMON_EXPORT_DIR:-} ]]; then
    export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
elif [[ -z ${X96_COMMON_BUILD_DIR:-} || -z ${X96_COMMON_EXPORT_DIR:-} ]]; then
    fail "fixture mode requires both isolated directories"
fi
[[ $# == 1 && $1 =~ ^[0-9a-f]{64}$ ]] || fail "expected one 64-digit lowercase hex OS ID"
os_id=$1
jobs=${JOBS:-6}
[[ $jobs =~ ^[1-9][0-9]*$ ]] || fail "JOBS must be a positive integer"
project=$(cd "$(dirname "$0")/.." && pwd -P)
build=$(cd "${X96_COMMON_BUILD_DIR:-/build}" && pwd -P) || fail "build directory must exist"
export_dir=$(cd "${X96_COMMON_EXPORT_DIR:-/export}" && pwd -P) || fail "export directory must exist"
for path in "$project" "$build" "$export_dir"; do
    [[ $path =~ ^/[-a-zA-Z0-9._/]+$ ]] || fail "paths must be Buildroot-safe absolute paths: $path"
done
[[ $build != "$export_dir" ]] || fail "build and export directories must differ"
board="$project/board/x96max"

build_lock="$build/.x96-common.lock"
export_lock="$export_dir/.x96-common.lock"
mkdir "$build_lock" || fail "common build directory is locked (or not writable): $build"
export_locked=false
cleanup() {
    if $export_locked; then rmdir "$export_lock"; fi
    rmdir "$build_lock"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir "$export_lock" || fail "candidate export directory is locked (or not writable): $export_dir"
export_locked=true
shopt -s nullglob dotglob
entries=("$export_dir"/*)
[[ ${#entries[@]} == 1 && ${entries[0]} == "$export_lock" ]] || fail "candidate export directory is not empty: $export_dir"
shopt -u nullglob dotglob

attempt=$(mktemp -d "$build/x96-common.XXXXXXXX")
echo "build-common: common candidate only (not deployable), attempt: $attempt" >&2
out="$attempt/output"
dl="$attempt/dl"
mkdir -p "$out" "$dl/linux" "$attempt/source-pins/linux" "$attempt/overlay/lib" "$attempt/overlay/etc"

python3 - "$project" "$attempt" <<'PY'
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

project, attempt = map(Path, sys.argv[1:])
board = project / "board/x96max"

with (project / "sources.lock.json").open() as source:
    sources = json.load(source)
with (attempt / "sources").open("w") as pins:
    for name in ("buildroot", "linux"):
        pin = sources[name]
        version, url, sha = (pin[key] for key in ("version", "url", "sha256"))
        parsed = urlsplit(url)
        if (not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
                or not re.fullmatch(r"[0-9a-f]{64}", sha)
                or not url.startswith("https://") or any(c.isspace() for c in url)
                or not parsed.hostname or parsed.username or parsed.password
                or parsed.path.rsplit("/", 1)[-1] != f"{name}-{version}.tar.xz"):
            sys.exit(f"build-common: invalid {name} source pin")
        print(version, url, sha, sep="\n", file=pins)

with (board / "fleet.json").open() as source:
    fleet = json.load(source)
if fleet.get("schema") != 1 or not isinstance(fleet.get("boards"), dict) or not fleet["boards"]:
    sys.exit("build-common: unsupported or empty fleet board registry")
dtbs = set()
for entry in fleet["boards"].values():
    dtb = entry["dtb"]
    if (not re.fullmatch(r"meson-[a-z0-9-]+\.dtb", dtb)
            or not (board / "dts/amlogic" / (dtb[:-4] + ".dts")).is_file()):
        sys.exit(f"build-common: invalid or missing fleet DTS for {dtb!r}")
    dtbs.add(dtb)
(attempt / "dtbs").write_text("\n".join(sorted(dtbs)) + "\n", encoding="ascii")
PY
{
    IFS= read -r br_version; IFS= read -r br_url; IFS= read -r br_sha
    IFS= read -r linux_version; IFS= read -r linux_url; IFS= read -r linux_sha
} < "$attempt/sources"
br_src="$attempt/buildroot-$br_version"
br_archive="$br_src.tar.xz"
linux_name="linux-$linux_version.tar.xz"
linux_archive="$dl/linux/$linux_name"
fetch() {
    curl --proto '=https' --proto-redir '=https' --fail --silent --show-error --location --output "$2" -- "$1"
}
check_sha() {
    printf '%s  %s\n' "$1" "$2" | sha256sum -c -
}
if [[ -n ${X96_COMMON_SOURCE_CACHE:-} ]]; then
    # Copy source archives, not lock files, extracted trees, build outputs,
    # symlinks or any configuration from a previous invocation. Each build
    # writes only its own download directory. The normal Buildroot package
    # hashes still apply to imported archives.
    python3 - "$X96_COMMON_SOURCE_CACHE" "$br_archive" "$dl" <<'PY'
import os
from pathlib import Path
import re
import shutil
import stat
import sys


def copy_regular(src, dest):
    info = src.lstat()
    if not stat.S_ISREG(info.st_mode):
        sys.exit("build-common: expected an ordinary cached source archive")
    with os.fdopen(os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        opened = os.fstat(handle.fileno())
        if (not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)):
            sys.exit("build-common: cached archive changed before reading")
        with dest.open("xb") as target:
            shutil.copyfileobj(handle, target)


source, br, dl = map(Path, sys.argv[1:])
if not source.is_absolute() or source.is_symlink() or not source.is_dir():
    sys.exit("build-common: source cache must be an absolute directory")
pinned = source / br.name
cache_dl = source / "dl"
if pinned.is_symlink() or not pinned.is_file() or cache_dl.is_symlink() or not cache_dl.is_dir():
    sys.exit("build-common: missing cached Buildroot tarball or dl directory")
copy_regular(pinned, br)
for folder in sorted(cache_dl.iterdir()):
    if folder.is_symlink() or not folder.is_dir() or not re.fullmatch(r"[A-Za-z0-9_.+-]+", folder.name):
        sys.exit("build-common: invalid source cache package directory")
    for archive in sorted(folder.iterdir()):
        supported = re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]*\.tar\.(?:xz|gz|bz2|lz|zst)", archive.name)
        tar_fixture = folder.name == "tar" and re.fullmatch(r"tar-[0-9.]+\.cpio\.gz", archive.name)
        if archive.is_symlink() or not archive.is_file() or not (supported or tar_fixture):
            sys.exit("build-common: invalid source cache archive")
        dest = dl / folder.name / archive.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        copy_regular(archive, dest)
PY
    [[ -f $linux_archive ]] || fail "missing cached Linux archive"
else
    fetch "$br_url" "$br_archive"
    fetch "$linux_url" "$linux_archive"
fi
check_sha "$br_sha" "$br_archive" || fail "Buildroot SHA-256 mismatch"
check_sha "$linux_sha" "$linux_archive" || fail "Linux SHA-256 mismatch"
# Give Buildroot's Linux downloader the same pin if it rechecks the cache.
printf 'sha256  %s  %s\n' "$linux_sha" "$linux_name" > "$attempt/source-pins/linux/linux.hash"
tar -xJf "$br_archive" -C "$attempt"

# Reuse only neutral board assets. Do not rsync legacy overlays, which carry
# per-machine settings, credentials and service launchers with live defaults.
cp -R "$board/overlay/lib/firmware" "$attempt/overlay/lib/"
cp -R "$board/overlay/etc/modules-load.d" "$attempt/overlay/etc/"

dtbs=()
dts=()
while IFS= read -r dtb; do
    dtbs+=("$dtb")
    dts+=("amlogic/${dtb%.dtb}")
done < "$attempt/dtbs"

# Keep board-specific drivers in linux.fragment. Add the storage/VFAT stack
# here and check the actual Kconfig result (even dependencies/defaults) below.
media_config=(CONFIG_SCSI=y CONFIG_BLK_DEV_SD=y CONFIG_USB_STORAGE=y CONFIG_VFAT_FS=y
              CONFIG_NLS_CODEPAGE_437=y CONFIG_NLS_ISO8859_1=y)
printf '%s\n' "${media_config[@]}" > "$attempt/linux-common.fragment"
linux_fragments="$board/linux.fragment $attempt/linux-common.fragment"
patch_dirs="$board/patches $attempt/source-pins"
cat > "$attempt/common.fragment" <<EOF
BR2_LINUX_KERNEL_CUSTOM_VERSION_VALUE="$linux_version"
BR2_LINUX_KERNEL_INTREE_DTS_NAME="${dts[*]}"
BR2_LINUX_KERNEL_CONFIG_FRAGMENT_FILES="$linux_fragments"
BR2_GLOBAL_PATCH_DIR="$patch_dirs"
BR2_ROOTFS_OVERLAY="$attempt/overlay"
BR2_ROOTFS_POST_FAKEROOT_SCRIPT_ARGS="$os_id"
EOF

br_make() {
    # The custom DTS directory must be copied for local #include dependencies.
    # Buildroot 2026.08.1 auto-adds every .dts/.dtso there; suppress only that
    # enumeration so the fleet-derived in-tree list is the sole target list.
    make -C "$br_src" O="$out" BR2_EXTERNAL="$project" BR2_DL_DIR="$dl" \
        LINUX_DTS_LIST= LINUX_DTSO_LIST= "$@"
}
br_make x96max_defconfig
(cd "$out" && "$br_src/support/kconfig/merge_config.sh" -m .config \
    "$board/ramboot-common.fragment" "$attempt/common.fragment")
br_make olddefconfig

require_config() {
    local config=$1 line
    shift
    [[ -s $config ]] || fail "missing actual config: $config"
    for line in "$@"; do
        grep -Fxq -- "$line" "$config" || fail "actual ${config##*/} lacks $line"
    done
}
require_config "$out/.config" \
    BR2_INIT_NONE=y BR2_LINUX_KERNEL_IMAGE=y BR2_PACKAGE_CFW=y BR2_PACKAGE_SIANO_TS=y \
    BR2_TARGET_ROOTFS_CPIO=y BR2_TARGET_ROOTFS_CPIO_FULL=y BR2_TARGET_ROOTFS_CPIO_GZIP=y BR2_TARGET_ROOTFS_CPIO_UIMAGE=y \
    'BR2_SYSTEM_DHCP=""' 'BR2_ROOTFS_POST_BUILD_SCRIPT=""' 'BR2_ROOTFS_POST_IMAGE_SCRIPT=""' \
    'BR2_ROOTFS_POST_FAKEROOT_SCRIPT="$(BR2_EXTERNAL_X96MAX_PATH)/board/x96max/common-rootfs-finalize.sh"' \
    "BR2_ROOTFS_POST_FAKEROOT_SCRIPT_ARGS=\"$os_id\"" "BR2_ROOTFS_OVERLAY=\"$attempt/overlay\"" \
    "BR2_LINUX_KERNEL_INTREE_DTS_NAME=\"${dts[*]}\"" "BR2_LINUX_KERNEL_VERSION=\"$linux_version\"" \
    "BR2_LINUX_KERNEL_CONFIG_FRAGMENT_FILES=\"$linux_fragments\"" "BR2_GLOBAL_PATCH_DIR=\"$patch_dirs\""
if grep -Eq '^BR2_TARGET_ROOTFS_(EXT2|TAR|INITRAMFS)=y$' "$out/.config"; then
    fail "unexpected disk, TAR or embedded initramfs target"
fi
if grep -Fxq 'BR2_ROOTFS_MERGED_USR=y' "$out/.config"; then
    fail "candidate requires separate /bin and /usr/bin"
fi
# Fail before the long toolchain/kernel build if a filtered project snapshot
# omitted a required local source tree or its patch driver.
require_local_source() {
    local option=$1 entry
    shift
    if grep -Fxq -- "$option=y" "$out/.config"; then
        for entry in "$@"; do
            [[ -f $project/$entry && -s $project/$entry && ! -L $project/$entry ]] ||
                fail "selected local package source missing: $entry"
        done
    fi
}
require_local_source BR2_PACKAGE_SIANO_TS vendor/siano-userland/siano-ts.c
require_local_source BR2_PACKAGE_MESON_VENC vendor/meson-sm1-codecs/Makefile vendor/meson-sm1-codecs/venc-h264/venc.c
require_local_source BR2_PACKAGE_PIX_TUNER vendor/pix-userland/Makefile vendor/pix-userland/firmware/dt295.bin scripts/apply-vendor-patches.sh
require_local_source BR2_PACKAGE_TORNE vendor/torne/third_party/arib25/arib_std_b25.c
# Explicitly bypass all/target-post-image; dependency packages and Linux are
# produced through rootfs-cpio without calling genimage or unit finalizers.
br_make -j"$jobs" rootfs-cpio
linux_config="$out/build/linux-$linux_version/.config"
if grep '^CONFIG_DEFAULT_INIT=' "$linux_config" | grep -Fxv 'CONFIG_DEFAULT_INIT=""' >/dev/null; then
    fail "kernel has a nonempty CONFIG_DEFAULT_INIT fallback"
fi
require_config "$linux_config" "${media_config[@]}" CONFIG_FAT_FS=y \
    CONFIG_BLK_DEV_INITRD=y CONFIG_RD_GZIP=y CONFIG_DEVTMPFS=y CONFIG_MSDOS_PARTITION=y \
    CONFIG_MMC=y CONFIG_MMC_BLOCK=y CONFIG_MMC_MESON_GX=y CONFIG_USB=y \
    CONFIG_USB_XHCI_HCD=y CONFIG_USB_XHCI_PLATFORM=y CONFIG_USB_DWC3=y CONFIG_USB_DWC3_MESON_G12A=y \
    CONFIG_PHY_MESON_G12A_USB2=y CONFIG_PHY_MESON_G12A_USB3_PCIE=y

images=(Image "${dtbs[@]}" rootfs.cpio.gz rootfs.cpio.uboot)
for file in "${images[@]}"; do
    [[ -f $out/images/$file && -s $out/images/$file ]] || fail "missing candidate artifact: $file"
done
# Copy then publish from the export filesystem. A failed/interrupted copy
# cannot publish SHA256SUMS; a nonempty partial export must not be reused.
stage=$(mktemp -d "$export_dir/.x96-candidate.XXXXXXXX")
for file in "${images[@]}"; do cp "$out/images/$file" "$stage/$file"; done
cp "$out/.config" "$stage/buildroot.config"
cp "$linux_config" "$stage/linux.config"
"$out/host/bin/aarch64-buildroot-linux-gnu-gcc" --version > "$stage/toolchain.txt"
files=("${images[@]}" buildroot.config linux.config toolchain.txt)
(cd "$stage" && sha256sum "${files[@]}" > SHA256SUMS)
for file in "${files[@]}" SHA256SUMS; do mv "$stage/$file" "$export_dir/$file"; done
rmdir "$stage"
echo "build-common: candidate exported to $export_dir (not deployable)"

#!/bin/sh
# Buildroot post-fakeroot: operate on the CPIO staging tree, never target/.
set -eu
fail() { echo "common-rootfs-finalize: $*" >&2; exit 1; }
[ "$#" -eq 2 ] || fail "expected the CPIO staging tree and OS ID"
root=$1
os_id=$2
[ -n "${BUILD_DIR:-}" ] && [ "$root" = "$BUILD_DIR/buildroot-fs/cpio/target" ] &&
    [ "$(cd "$root" && pwd -P)" = "$root" ] || fail "not the CPIO staging tree"
case "$os_id" in *[!0123456789abcdef]*) fail "invalid OS ID" ;; esac
[ "${#os_id}" -eq 64 ] || fail "invalid OS ID"

# Only fixed staging paths are touched; reject links in parent directories.
for dir in "$root/etc" "$root/etc/default" "$root/etc/init.d" "$root/etc/network" "$root/etc/x96" \
    "$root/root" "$root/bin" "$root/sbin" "$root/usr" "$root/usr/bin" "$root/usr/sbin"; do
    [ ! -L "$dir" ] && { [ ! -e "$dir" ] || [ -d "$dir" ]; } || fail "invalid staging directory: $dir"
done
[ -f "$root/bin/busybox" ] && [ ! -L "$root/bin/busybox" ] && [ -x "$root/bin/busybox" ] ||
    fail "missing executable /bin/busybox"
# The entry never imports the legacy overlays. Remove these paths from the
# CPIO too, including any package defaults and Dropbear's runtime symlink.
rm -rf -- "$root/etc/bcas" "$root/etc/dropbear" "$root/etc/ssh" "$root/root/.ssh"
rm -f -- "$root/etc/hostname" "$root/etc/network/interfaces" "$root/etc/network/wait-carrier" \
    "$root/etc/default/bcas-linux" "$root/etc/default/pix-stream-linux" "$root/etc/default/dropbear" \
    "$root/etc/inittab" "$root/etc/init.d/rcS" "$root/init" "$root/etc/x96/os-id"
# Eliminate Linux's default init fallback paths if /init cannot be executed.
rm -f -- "$root/sbin/init" "$root/etc/init" "$root/bin/init" "$root/bin/sh" \
    "$root/usr/sbin/init" "$root/usr/bin/init" "$root/usr/bin/sh"

install -d -m 0755 "$root/etc/x96"
printf "%s\n" "$os_id" > "$root/etc/x96/os-id"
chmod 0644 "$root/etc/x96/os-id"

# Replace this placeholder only with the verified early init that binds an
# individual bundle before any normal service is started. No fallback to init.
install -m 0755 "$(dirname "$0")/common-stop-init" "$root/init"
chown 0:0 "$root/etc/x96" "$root/etc/x96/os-id" "$root/init"

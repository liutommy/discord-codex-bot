#!/bin/bash
# Builds the kernel and the system image of the agent VMs from the signed Ubuntu noble archive.
#   image/build.sh OUT       writes OUT/{Image,initrd.img,base.img,SHA256SUMS,packages.txt}
# Needs root on arm64 Ubuntu 24.04 with a few GB of free space, best a machine that is thrown away afterwards, because the
# packages run their install scripts in a chroot here.
set -euo pipefail
export LC_ALL=C DEBIAN_FRONTEND=noninteractive; umask 022
OUT=$(realpath -m "${1:?usage: image/build.sh OUT}"); HERE=$(cd "$(dirname "$0")/.." && pwd)
MIRROR=http://ports.ubuntu.com/ubuntu-ports
UV=0.14.0
PLAYWRIGHT=1.66.1
PACKAGES=(ca-certificates curl wget git openssh-client rsync iproute2 iputils-ping bind9-dnsutils netcat-openbsd
  procps psmisc lsof file less nano tree bc zip unzip xz-utils zstd bzip2 patch build-essential pkg-config
  python3 python3-venv python3-pip python3-dev python3-numpy python3-pil python3-pypdf
  ffmpeg jq sqlite3 poppler-utils fonts-noto-cjk)
# In load order. overlay is for the member's changes to the system, virtio-rng feeds --device virtio-rng, rtc-pl031 sets the
# clock (without it the guest is in 1970).
MODULES=(fs/overlayfs/overlay net/vmw_vsock/vsock net/vmw_vsock/vmw_vsock_virtio_transport_common
  net/vmw_vsock/vmw_vsock_virtio_transport drivers/char/hw_random/virtio-rng drivers/rtc/rtc-pl031)
BUILTIN=(VIRTIO_PCI VIRTIO_BLK VIRTIO_NET INET EXT4_FS DEVTMPFS TMPFS CGROUPS CGROUP_PIDS MEMCG PCI_HOST_GENERIC BLK_DEV_INITRD)
die() { echo "build.sh: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "needs root"
[ "$(uname -m)" = aarch64 ] || die "needs arm64"

apt-get -q update
apt-get -q -y install debootstrap ubuntu-keyring e2fsprogs zstd curl >/dev/null
mkdir -p "$OUT"
B=$(mktemp -d /var/tmp/agentvm.XXXXXX); R=$B/root
cleanup() { umount -q "$R/proc" 2>/dev/null || true; rm -rf --one-file-system "$B"; }
trap cleanup EXIT

# ---- system
debootstrap --variant=minbase --components=main,universe --keyring=/usr/share/keyrings/ubuntu-archive-keyring.gpg noble "$R" "$MIRROR" >/dev/null
for suite in noble noble-updates noble-security; do echo "deb $MIRROR $suite main universe"; done > "$R/etc/apt/sources.list"
printf '#!/bin/sh\nexit 101\n' > "$R/usr/sbin/policy-rc.d"; chmod 755 "$R/usr/sbin/policy-rc.d"      # no services
mount -t proc proc "$R/proc"
chroot "$R" apt-get -q update
chroot "$R" apt-get -q -y dist-upgrade >/dev/null
chroot "$R" apt-get -q -y install --no-install-recommends "${PACKAGES[@]}" >/dev/null
chroot "$R" dpkg-query -W > "$OUT/packages.txt"

# ---- kernel
KERNEL=$(chroot "$R" apt-cache depends linux-image-virtual | awk '/Depends: linux-image-[0-9]/{print $2}')
[ -n "$KERNEL" ] || die "no kernel package found"
mkdir "$R/debs"
chroot "$R" sh -c "cd /debs && apt-get -q download $KERNEL linux-modules-${KERNEL#linux-image-} linux-modules-extra-${KERNEL#linux-image-}" >/dev/null
for deb in "$R"/debs/*.deb; do dpkg-deb -x "$deb" "$B/kernel"; done
rm -rf "$R/debs"
echo "$KERNEL" >> "$OUT/packages.txt"
for name in "${BUILTIN[@]}"; do grep -q "^CONFIG_$name=y$" "$B"/kernel/boot/config-* || die "CONFIG_$name is not built in"; done
zcat "$B"/kernel/boot/vmlinuz-* > "$OUT/Image"
[ "$(dd if="$OUT/Image" bs=1 skip=56 count=4 status=none)" = "ARMd" ] || die "not an uncompressed arm64 Image"
mkdir -p "$R/usr/lib/agentvm-modules"
for module in "${MODULES[@]}"; do
  zstd -q -d "$B"/kernel/lib/modules/*/kernel/"$module".ko.zst -o "$R/usr/lib/agentvm-modules/$(basename "$module").ko"
  echo "$(basename "$module").ko" >> "$R/usr/lib/agentvm-modules/order"
done
# vfkit insists on an initrd. This one is a cpio that holds nothing, so the kernel finds no /init and mounts root= itself.
python3 -I - "$OUT/initrd.img" <<'E'
import sys
name = b"TRAILER!!!\0"
head = b"070701" + b"".join(b"%08X" % v for v in (0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, len(name), 0))
open(sys.argv[1], "wb").write((head + name).ljust(4096, b"\0"))
E

# ---- uv, checked against the sums that its release publishes
uv=uv-aarch64-unknown-linux-musl.tar.gz
for file in "$uv" "$uv.sha256"; do
  curl -fsSL --retry 3 -o "$B/$file" "https://github.com/astral-sh/uv/releases/download/$UV/$file"
done
(cd "$B" && sha256sum -c "$uv.sha256")
tar -xzf "$B/$uv" --strip-components=1 -C "$R/usr/local/bin"

# ---- a browser. The headless shell alone, because the VM has no screen.
chroot "$R" pip3 install -q --no-cache-dir --break-system-packages --root-user-action=ignore "playwright==$PLAYWRIGHT"
chroot "$R" env PLAYWRIGHT_BROWSERS_PATH=/opt/browsers playwright install --with-deps --only-shell chromium >/dev/null

# ---- what is ours
install -m 755 "$HERE/guest/agent.py" "$R/usr/sbin/agent"
mkdir -p "$R"/{disk,member,work}
echo workspace > "$R/etc/hostname"
printf '127.0.0.1 localhost workspace\n::1 localhost\n' > "$R/etc/hosts"
rm -f "$R/etc/resolv.conf"; printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$R/etc/resolv.conf"
# The network has no IPv6, and apt would try it first.
echo 'Acquire::ForceIPv4 "true";' > "$R/etc/apt/apt.conf.d/99agentvm"
rm -rf "$R"/var/lib/apt/lists/* "$R"/var/cache/apt/*.bin "$R"/var/cache/apt/archives/*.deb "$R"/usr/share/{doc,man}/* "$R"/var/log/*.log
umount "$R/proc"
[ -z "$(ls -A "$R/proc")" ] || die "/proc is not empty"
kb=$(du -sk --apparent-size "$R" | cut -f1); files=$(find "$R" | wc -l)
truncate -s $((kb + files * 4 + kb / 20 + 8192))k "$OUT/base.img"
mke2fs -q -t ext4 -m 0 -O ^has_journal,^resize_inode -N $((files + 64)) -L agentvm -d "$R" "$OUT/base.img"
(cd "$OUT" && sha256sum Image initrd.img base.img > SHA256SUMS)
ls -l "$OUT"

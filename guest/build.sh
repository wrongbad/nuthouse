#!/bin/bash
# Run on a disposable Debian builder, never on the project host as root.
set -euo pipefail
cd "$(dirname "$0")"
out=$(realpath -m "${1:?provide a new absolute output directory}")
mkdir "$out"
root=$(mktemp -d)
trap 'rm -rf --one-file-system "$root"' EXIT
arch=$(dpkg --print-architecture)
case "$arch" in amd64|arm64) ;; *) exit 2 ;; esac
debootstrap --variant=minbase --keyring=/usr/share/keyrings/debian-archive-keyring.gpg --include="ca-certificates,linux-image-$arch,initramfs-tools,systemd-sysv,python3,git,udev,passwd,procps,e2fsprogs,util-linux" trixie "$root" https://deb.debian.org/debian /usr/share/debootstrap/scripts/sid
chroot "$root" useradd -m -s /bin/bash dev
chroot "$root" apt-get clean
install -m755 launch "$root/opt/"
install -m644 start.py "$root/opt/"
install -m644 nuthouse.service "$root/etc/systemd/system/"
systemctl --root="$root" mask getty.target serial-getty@.service
systemctl --root="$root" enable nuthouse.service
printf 'virtio_pci\nvirtio_blk\nvirtio_console\n' >> "$root/etc/initramfs-tools/modules"
chroot "$root" update-initramfs -u -k all
cp "$root"/boot/initrd.img-* "$out/initrd"
cp "$root"/boot/vmlinuz-* "$out/kernel"
if [[ "$arch" == arm64 ]] && gzip -t "$out/kernel" 2>/dev/null; then
    mv "$out/kernel" "$out/kernel.gz"
    gzip -d "$out/kernel.gz"
fi
rm -f "$root"/boot/{vmlinuz-*,initrd.img-*}
rm -rf "$root/var/lib/apt/lists/"*
du -sh "$root" "$out/kernel" "$out/initrd"
truncate -s0 "$root/etc/machine-id"
rm -f "$root/var/lib/systemd/random-seed"
truncate -s 4G "$out/root.raw"
mkfs.ext4 -q -F -d "$root" "$out/root.raw"
chmod 444 "$out"/*

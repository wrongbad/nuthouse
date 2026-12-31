"""Host launcher. Project content is data, never a host command."""
import argparse
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib


def project(path):
    path = path.resolve()
    return next((p for p in (path, *path.parents) if (p / ".git").exists()), path)


def settings(root, args):
    config = root / ".akbox.toml"
    data = {}
    if config.is_symlink():
        raise ValueError("refusing symlinked configuration")
    if config.exists():
        if not config.is_file() or config.stat().st_size > 65536:
            raise ValueError("invalid configuration file")
        data = tomllib.loads(config.read_text())
    vm = data.get("vm", {})
    defaults = dict(cpus=2, memory_mib=2048, disk_gib=16)
    if set(data) - {"vm"} or not isinstance(vm, dict) or set(vm) - defaults.keys():
        raise ValueError("unknown configuration key")
    for key, (low, high) in dict(cpus=(1, 16), memory_mib=(512, 32768),
                                 disk_gib=(4, 512)).items():
        override = getattr(args, key)
        n = vm.get(key, defaults[key]) if override is None else override
        if type(n) is not int or not low <= n <= high:
            raise ValueError(f"{key} must be an integer in {low}..{high}")
        defaults[key] = n
    return defaults


def command(system, arch, base, disk, seed, vm):
    if any(ch in str(p) for p in (base, disk, seed) for ch in ',\n"'):
        raise ValueError("unsupported character in VM storage path")
    kernel, initrd = base / "kernel", base / "initrd"
    cpu, ram = str(vm["cpus"]), str(vm["memory_mib"])
    boot = "root=/dev/vda rw rootwait quiet console="
    if system == "Darwin":
        return ["vfkit", "--cpus", cpu, "--memory", ram, "--bootloader",
                f'linux,kernel={kernel},initrd={initrd},cmdline="{boot}hvc0"',
                "--device", f"virtio-blk,path={disk}",
                "--device", f"virtio-blk,path={seed}",
                "--device", "virtio-serial,stdio", "--device", "virtio-rng"]
    if system != "Linux" or arch not in ("x86_64", "aarch64"):
        raise ValueError("requires macOS or x86_64/aarch64 Linux")
    arm = arch == "aarch64"
    return [f"qemu-system-{arch}", "-machine", "virt" if arm else "q35",
            "-accel", "kvm", "-cpu", "host", "-smp", cpu, "-m", ram,
            "-nodefaults", "-no-user-config", "-nic", "none", "-display", "none",
            "-monitor", "none", "-serial", "stdio", "-no-reboot",
            "-kernel", str(kernel), "-initrd", str(initrd), "-append",
            boot + ("ttyAMA0" if arm else "ttyS0"),
            "-drive", f"file={disk},if=virtio,format=raw",
            "-drive", f"file={seed},if=virtio,format=raw,readonly=on"]


def make_seed(path, root, argv, fresh):
    with tarfile.open(path, "w") as tar:
        payload = json.dumps(argv).encode()
        info = tarfile.TarInfo("argv.json")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
        if fresh:
            if not (root / ".git").exists():
                raise ValueError("initial import requires a Git repository")
            # Only committed blobs. No checkout filters, hooks or host working files.
            rev = subprocess.check_output(["git", "-C", root, "rev-parse",
                                           "--verify", "HEAD"]).strip().decode()
            with tempfile.TemporaryFile() as snapshot:
                subprocess.run(["git", "-C", root, "archive", "--format=tar",
                                rev], stdout=snapshot, check=True)
                info = tarfile.TarInfo("source.tar")
                info.size = snapshot.tell()
                snapshot.seek(0)
                tar.addfile(info, snapshot)


def clone(src, dst, size, system):
    if src.stat().st_size > size:
        raise ValueError("disk smaller than base")
    tmp = dst.with_suffix(".partial")
    try:
        tmp.unlink(missing_ok=True)
        if system == "Darwin":
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.clonefile(os.fsencode(src), os.fsencode(tmp), 0):
                raise OSError(ctypes.get_errno(), "APFS clone failed")
        else:
            subprocess.run(["cp", "--reflink=auto", "--sparse=always", src, tmp],
                           check=True)
        tmp.chmod(0o600)
        with tmp.open("r+b") as f:
            f.truncate(size)
        tmp.rename(dst)
    finally:
        tmp.unlink(missing_ok=True)


def setup_report(base, binary, arch, missing):
    if not missing:
        return f"akbox: found {binary} and the guest image in {base}. Boot not tested."
    lines = ["akbox: VM setup incomplete. No VM started."]
    if binary in missing:
        if binary == "vfkit":
            lines += ["", "Install vfkit on this Mac (requires Homebrew, https://brew.sh):",
                      "  brew install vfkit"]
        else:
            package = "qemu-system-arm" if arch == "aarch64" else "qemu-system-x86"
            lines += ["", f"Install {binary} (Debian/Ubuntu):",
                      f"  sudo apt install {package}"]
    if "/dev/kvm" in missing:
        lines += ["", "KVM is unavailable. Check virtualization and device permissions:",
                  "  ls -l /dev/kvm", "  id -nG",
                  "If the device belongs to group kvm, join it and log in again:",
                  '  sudo usermod -aG kvm "$USER"']
    absent = [Path(p).name for p in missing if Path(p).parent == base]
    if absent:
        deb = "arm64" if arch in ("aarch64", "arm64") else "amd64"
        lines += ["", f"Missing in {base}: {', '.join(absent)}",
                  "The Python package does not include the Linux guest image.",
                  f"On a disposable Debian 13 {deb} VM with SSH access, run:",
                  "  sudo apt update",
                  "  sudo apt install git debootstrap ca-certificates e2fsprogs systemd",
                  "  git clone https://github.com/wrongbad/akern-sandbox.git",
                  "  cd akern-sandbox",
                  "  sudo ./guest/build.sh /tmp/akbox-base",
                  "", "Back on this host, replace USER@BUILDER with the VM's SSH login:",
                  f"  mkdir -p -m 700 {shlex.quote(str(base))}",
                  f"  scp 'USER@BUILDER:/tmp/akbox-base/*' {shlex.quote(str(base))}/"]
        if len(absent) < 3:
            lines.insert(-2, "  WARNING: Back up existing base files before copying a matched set.")
    lines += ["", "Verify setup, then start a shell from your Git checkout:",
              "  akbox --doctor && akbox bash -i"]
    return "\n".join(lines)


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", action="store_true", help="print plan without booting")
    parser.add_argument("--doctor", action="store_true", help="check prerequisites and show setup commands")
    parser.add_argument("--json", action="store_true", help="machine-readable --doctor output")
    for opt in ("cpus", "memory-mib", "disk-gib"):
        parser.add_argument("--" + opt, type=int)
    parser.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.json and not args.doctor:
        parser.error("--json requires --doctor")
    root = project(Path.cwd())
    vm = settings(root, args)
    home = Path(os.getenv("AKBOX_HOME", Path.home() / ".local/share/akbox")).resolve()
    base = home / "base"
    state = home / "projects" / hashlib.sha256(os.fsencode(root)).hexdigest()[:24]
    disk, seed = state / "disk.raw", state / "request.raw"
    system = platform.system()
    cmd = command(system, platform.machine(), base, disk, seed, vm)
    argv = args.argv or ["bash", "-i"]
    missing = [str(base / f) for f in ("kernel", "initrd", "root.raw")
               if not (base / f).is_file()]
    if not shutil.which(cmd[0]):
        missing.append(cmd[0])
    if system == "Linux" and not os.access("/dev/kvm", os.R_OK | os.W_OK):
        missing.append("/dev/kvm")
    if args.plan or args.json:
        print(json.dumps(dict(root=str(root), vm=vm, launch=cmd, guest=argv,
                              missing=missing, existing=disk.exists()), indent=2))
        return int(args.doctor and bool(missing))
    if args.doctor or missing:
        print(setup_report(base, cmd[0], platform.machine(), missing),
              file=sys.stdout if args.doctor else sys.stderr)
        return int(bool(missing))
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        size = vm["disk_gib"] << 30
        if disk.exists() and disk.stat().st_size != size:
            raise ValueError("existing disk size differs; resize is not implemented")
        try:
            make_seed(seed, root, argv, not (state / "initialized").exists())
            if not disk.exists():
                clone(base / "root.raw", disk, size, system)
            result = subprocess.run(cmd, pass_fds=(lock.fileno(),))
            if result.returncode == 0:
                (state / "initialized").touch()
            return result.returncode
        finally:
            seed.unlink(missing_ok=True)


def main():
    os.umask(0o077)
    try:
        return run()
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        print(f"akbox: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

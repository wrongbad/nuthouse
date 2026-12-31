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


def config_paths(key):
    xdg = os.getenv("XDG_CONFIG_HOME")
    directory = (Path(xdg) if xdg and Path(xdg).is_absolute()
                 else Path.home() / ".config") / "akbox"
    return directory / "config.toml", directory / "projects" / f"{key}.toml"


def init_config(path, label):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(f"""# Personal akbox settings for {ascii(label)}
# Uncomment individual overrides. Commands run inside the Linux guest.
# command = ["bash", "-i"]

[vm]
# cpus = 2
# memory_mib = 2048
# disk_gib = 16
""")
    except FileExistsError:
        pass


def settings(paths, args):
    vm = dict(cpus=2, memory_mib=2048, disk_gib=16)
    argv = ["bash", "-i"]
    for config in paths:
        if config.is_symlink():
            raise ValueError(f"{config}: refusing symlinked configuration")
        if not config.exists():
            continue
        if not config.is_file() or config.stat().st_size > 65536:
            raise ValueError(f"{config}: invalid configuration file")
        try:
            data = tomllib.loads(config.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"{config}: {exc}") from exc
        overrides = data.get("vm", {})
        if (set(data) - {"vm", "command"} or not isinstance(overrides, dict)
                or set(overrides) - vm.keys()):
            raise ValueError(f"{config}: expected command and/or [vm] resource settings")
        vm.update(overrides)
        argv = data.get("command", argv)
        if (not isinstance(argv, list) or not argv
                or any(not isinstance(s, str) or "\0" in s for s in argv)
                or not argv[0].strip()):
            raise ValueError(f'{config}: command must be an argv list, e.g. ["bash", "-i"]')
    for key, (low, high) in dict(cpus=(1, 16), memory_mib=(512, 32768),
                                 disk_gib=(4, 512)).items():
        override = getattr(args, key)
        if override is not None:
            vm[key] = override
        if type(vm[key]) is not int or not low <= vm[key] <= high:
            raise ValueError(f"{key} must be an integer in {low}..{high}")
    return vm, args.argv or argv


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
    config = parser.add_mutually_exclusive_group()
    config.add_argument("--config-path", action="store_true", help="print personal config path")
    config.add_argument("--init-config", action="store_true", help="create a personal template if absent and print its path")
    parser.add_argument("--global", dest="use_global", action="store_true", help="target user defaults with --init-config or --config-path")
    for opt in ("cpus", "memory-mib", "disk-gib"):
        parser.add_argument("--" + opt, type=int)
    parser.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.json and not args.doctor:
        parser.error("--json requires --doctor")
    root = project(Path.cwd())
    key = hashlib.sha256(os.fsencode(root)).hexdigest()[:24]
    paths = config_paths(key)
    if args.init_config or args.config_path:
        if args.plan or args.doctor or args.argv:
            parser.error("config path commands cannot be combined with a launch or check")
        target = paths[0 if args.use_global else 1]
        if args.init_config:
            init_config(target, "all projects" if args.use_global else str(root))
        print(target)
        return 0
    if args.use_global:
        parser.error("--global requires --init-config or --config-path")
    vm, argv = settings(paths, args)
    home = Path(os.getenv("AKBOX_HOME", Path.home() / ".local/share/akbox")).resolve()
    base = home / "base"
    state = home / "projects" / key
    disk, seed = state / "disk.raw", state / "request.raw"
    system = platform.system()
    cmd = command(system, platform.machine(), base, disk, seed, vm)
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

# akern-sandbox

Experimental offline Linux project VM launcher for macOS (vfkit) and Linux
(QEMU/KVM). Python 3.11+, no runtime Python dependencies. This first milestone
boots a shell by design. Provider VMs, inference transport, automated image
distribution and akern installation are still to come. No hardware boot has
been verified yet. Use disposable projects only.

## Inspect before running

From this checkout, install in a virtual environment or use uv.

    uv tool install .
    akbox --plan
    akbox --doctor

Both checks leave the VM stopped. The doctor prints platform-specific setup
commands and exits nonzero for missing dependencies. Use `akbox --doctor --json`
for scripts or `akbox --plan` for the launch arguments.

On macOS run `brew install vfkit`. The guest image is a separate prerequisite.
The doctor shows how to build it on a disposable Debian VM with the same CPU
architecture and copy it back via SSH. Never run the builder on macOS.
The longer entry point is akern-sandbox. To test the host code
without installing anything, run python3 -m unittest -v.

## Prepare a base

On a disposable, native-architecture Debian 13 VM with debootstrap,
ca-certificates, e2fsprogs and systemd installed, review guest/build.sh and run
the following from this checkout. The builder needs root and Debian mirror access.

    sudo guest/build.sh /tmp/akbox-base

Copy kernel, initrd and root.raw from that new directory to
~/.local/share/akbox/base/ on the host. Use a private directory outside the
repository. AKBOX_HOME overrides the parent of base. Keep the base unchanged
while using derived disks. Use a native uncompressed ARM64 kernel on Apple
Silicon. Install vfkit on macOS or the matching qemu-system binary on Linux
with access to /dev/kvm. Use the same APFS volume for base and projects on Mac.
Linux uses GNU cp with reflink when supported and sparse copy otherwise.

## First session

From a trusted Git checkout with at least one commit, try

    akbox --plan --memory-mib 1024 bash -i
    akbox --memory-mib 1024 bash -i

Check id, pwd, ls /sys/class/net and df -h /. Create a scratch file,
exit and run again to check persistence. Only loopback should exist. The
guest requests poweroff on command exit. The launcher reports hypervisor
status, which does not confirm guest command success.

## Personal workspace settings

From anywhere in a checkout, create and edit your personal settings.

    nano "$(akbox --init-config)"

For defaults across all projects use `nano "$(akbox --global --init-config)"`.
Both commands preserve existing files. Use `--config-path` instead of
`--init-config` to locate a file without creating it.

Example TOML (put command above the VM section)

    command = ["omnigent"]

    [vm]
    memory_mib = 1024

Run `akbox --plan` to check the effective command and resources without booting.
Then `akbox` starts your command. Use `akbox bash -i` for a one-off shell.
The command is an argument list executed as dev in the guest workspace.
For multi-step startup use a guest script. Tools and their integration must
already exist in the guest. This does not install Omnigent or connect providers.
Do not put secrets in command arguments, which appear in plan output.

User defaults live in ~/.config/akbox/config.toml, and each checkout gets
~/.config/akbox/projects/<id>.toml using the same resolved path ID as its disk.
XDG_CONFIG_HOME overrides ~/.config. CLI options take priority over checkout
settings, then user defaults, then built-ins. VM fields merge individually.
A command replaces the entire default argument list.

Previous versions read .akbox.toml in the checkout. That file is now ignored.
Manually copy any wanted [vm] values into your personal file, especially
disk_gib for existing disks. Nothing is automatically migrated.

CLI flags override the file. For a larger VM try --cpus 8 --memory-mib 20480
--disk-gib 128 before the guest command. Review resource requests before boot.
Disk capacity is fixed on first launch. CPU and memory can change on restart.

## Data boundaries

* One persistent raw disk per resolved project path under AKBOX_HOME/projects.
  A lock excludes concurrent launches. Reusing the path reuses the disk.
* Initial import uses git archive HEAD, including any committed secrets.
  No .git history, local edits, untracked files or submodule contents. The
  project root becomes /home/dev/workspace regardless of starting directory.
* No host mount, agent forwarding or NIC is configured. The terminal is still
  connected directly to guest output. Only use trusted host Git metadata,
  trusted executables and a terminal appropriate for untrusted output.
* Guest edits stay on the disk. No export, eviction or synchronization yet.
  Keep backups. Never delete a disk containing work you need. If first boot
  failed before import, stop the VM and remove only the initialized marker
  next to disk.raw to resend a snapshot. Existing workspaces skip import.

## Next milestones

1. Verify real boots on both backends and add a guest readiness/exit handshake.
2. Add reviewed source export and independent session preservation before GC.
3. Ship verified base artifacts and offline akern installation.
4. Connect disposable per-provider VMs through an inference-only channel
   with external egress enforcement and explicit version upgrades.

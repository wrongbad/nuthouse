# akern-sandbox

Experimental offline Linux project VM launcher for macOS (vfkit) and Linux
(QEMU/KVM). Python 3.11+, no runtime Python dependencies. The first milestone
boots a shell. Provider VMs, inference transport and akern installation are
still to come. Use disposable projects only.

## First run

On a Mac with Homebrew, run these commands from the launcher checkout.

    brew install vfkit
    uv tool install -e .
    akbox bash -i

On Linux, install the matching QEMU system package with access to /dev/kvm
instead of vfkit. Run `akbox --doctor` for platform-specific checks and
`akbox --plan` to inspect the launch. Neither downloads anything or boots a VM.
Add `--json` to doctor for scripts.

The first launch downloads a pinned ~284 MiB Debian 13 minbase image for your CPU from
this repository's GitHub releases. No existing guest, SSH setup or Docker
installation is needed. To download separately use `akbox --install-base`.
This also works outside a Git checkout. The host needs internet for this step.
The guest has no NIC.

## Image storage and trust

The launcher checks the compressed file against the SHA-256 in akbox.py
before unpacking three regular files into a staging directory. It installs
them together under ~/.local/share/akbox/base. Existing bases are reused
without checking for upgrades. A partial install requires manual inspection.
Use AKBOX_HOME to select a different private data directory outside your repo.

The base disk has a 4 GiB logical size. Zero-filled chunks are stored as
holes. Keep base and project disks on the same APFS volume on macOS.
Linux uses GNU cp with reflink when supported and sparse copy otherwise.
Clones grow on first boot. Each project's disk contains both OS and workspace.

For maintainers, .github/workflows/base.yml builds native images with
guest/build.sh on disposable GitHub runners. A new build is opt-in until
a maintainer reviews its hashes and changes BASE_REV and BASE_DIGEST.
Run `python3 -m unittest -v` for host tests. The boot workflow uses QEMU
software emulation to check both guest architectures and persistence.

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
